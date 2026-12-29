# Lab jumpbox

The jumpbox is one Ubuntu VM that routes for every lab VLAN. It is:

- the default gateway and DHCP server for each lab VLAN;
- a Tailscale subnet router that advertises one `/24` per lab VLAN to the
  Headscale tailnet, so a student on the VPN reaches the lab networks the
  policy grants them directly;
- optionally, a Zeek/RITA sensor on the lab trunk.

Students do not need to log in to the jumpbox. If the jumpbox stops, every
lab VLAN loses DHCP and every student loses VPN access to the labs.

```
student laptop ──tailnet── Headscale (vpn.example.edu)
                               │
                 jumpbox (tag:jumpbox, advertises one /24 per VLAN, no SNAT)
                 ├─ net0  management: vmbr0, VLAN 1, DHCP
                 └─ net1  trunk: vmbr0, untagged, firewall on
                     ├─ vlan100  10.100.0.1/24  ─ student entry network
                     ├─ vlan200  10.100.1.1/24  ─ student internal network
                     ├─ vlan300  10.100.2.1/24  ─ group entry network
                     └─ vlan400  10.100.4.1/24  ─ group internal network …
```

Three scripts build it. Each one runs where its comment says, and each is a
dry run unless you pass `--apply`:

| Script | Runs on | Does |
|--------|---------|------|
| `scripts/jumpbox_provision.sh` | the Proxmox node | creates the VM: cloud image, full disk, two NICs, cloud-init login |
| `scripts/jumpbox_configure.sh` | the jumpbox | netplan VLAN gateways, dnsmasq, forwarding sysctls, root disk growth; optionally Tailscale, key-only SSH, staff-only SSH, inter-VLAN isolation, Zeek/RITA |
| `scripts/jumpbox_accounts.sh` | the jumpbox | optional student SSH accounts: `create`, `lock-stale`, `unlock` |

`scripts/jumpbox_netgen.py` renders the netplan and dnsmasq files for
`jumpbox_configure.sh`. Settings come from `scripts/site.env`; see the
jumpbox section of `scripts/site.env.example`.

## Address plan

One setting, `VLAN_BANDS`, is the whole VLAN layout. The portal allocates
every VLAN from it and the jumpbox routes exactly it, so it must have the
same value in the portal's `.env` and in `scripts/site.env`. Each band is
`name:first-last:offset:third`, and VLAN tag *N* in a band gets the /24
`10.<N-offset>.<third>.0/24`. The jumpbox holds `.1`, and dnsmasq leases
`.50` to `.254` for 12 hours. The default:

```
VLAN_BANDS="entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4"
#           name:first-last:offset:third  ->  VLAN N = 10.<N-offset>.<third>.1/24
```

| Band | Default VLANs | Default network | Portal pool |
|------|---------------|-----------------|-------------|
| `entry` | 100–199 | `10.<N>.0.0/24` | per-student entry VLAN: student *i* gets `first+i` |
| `internal` | 200–299 | `10.<N-100>.1.0/24` | per-student internal VLAN: student *i* gets `first+i` |
| `group-entry` | 300–399 | `10.<N-200>.2.0/24` | group entry VLAN: the first free tag |
| `group-internal` | 400–500 | `10.<N-300>.4.0/24` | group internal VLAN: the first free tag |

A student's two networks share the second octet: entry VLAN 142 is
`10.142.0.0/24` and internal VLAN 242 is `10.142.1.0/24`. The roster holds
as many students as the `entry` band has tags (100 by default); the
changeover and the seed refuse a larger one.

The portal refuses to start unless the layout satisfies these rules, each
because something depends on it:

- `entry`, `internal`, `group-entry` and `group-internal` each appear
  exactly once: they are the pools the portal allocates from. Other bands
  may be added for the jumpbox to route; the portal never assigns them.
- No two bands share a tag or a subnet.
- `internal` has exactly as many tags as `entry`, because a student's pair
  is one index into both bands.
- `group-internal` has at least as many tags as `group-entry`, because each
  group takes one tag from each. The default's `group-internal` holds one
  tag more (400–500).
- Every tag lies in 2–4094 and every derived address is valid
  (`0 <= N-offset <= 255`, `0 <= third <= 255`).
- With `aws` or `gcp` enabled, no tag is above 500: a cloud gives each VLAN
  tag its own network slot, and slot 500 is the highest.
- Every stored student pair (users and the whitelist) lies in the `entry`
  and `internal` bands.
- `VLAN_BANDS` equals the layout recorded in the database while any student
  pair is stored. The portal records its layout on its first start (and
  again whenever it changes with no pair stored). A changed layout can keep
  every tag inside its band yet move it to another subnet (a new offset or
  third octet), so startup refuses it, naming the recorded and the new
  layout, instead of cutting students off their labs.

The bands describe what the jumpbox serves. A group or KOTH game given an
explicit VLAN outside every band is allowed, and startup names each one in
a warning, but the jumpbox and the Headscale policy do not route it; that
VLAN is the operator's to route.

To change `VLAN_BANDS` while students are stored, do it between terms:

1. Destroy every lab, then stop the portal
   (`docker compose -f <PORTAL_COMPOSE> stop vm-automation`). The accept
   refuses while any VM record is live or a deployment is being admitted,
   because a running lab keeps its old addresses.
2. Set the new value in the portal's `.env` and in `scripts/site.env`. The
   accept records the value the portal's `.env` holds.
3. Accept it in a one-off container:
   `docker compose -f <PORTAL_COMPOSE> run --rm vm-automation python
   scripts/accept_vlan_layout.py`. This dry run prints the recorded and new
   layouts and every student network that moves, `old subnet -> new subnet`.
   Re-run it with `--apply` to record the new layout. The live-VM check and
   the write run in one transaction under the lock deployment admission
   takes, so no deployment can slip in between.
4. Start the portal, re-run `jumpbox_configure.sh --apply` on the jumpbox,
   and re-run `scripts/apply_headscale_policy.sh --apply`, which refuses
   while the portal's exported bands and `scripts/site.env` differ.

A portal process still running the old layout (one that was not stopped)
refuses every deployment after the accept with `portal VLAN layout differs
from the recorded layout — restart required`. With no student pair stored,
setting the same value in both files and step 4 are enough: the portal
records the new layout itself.

The record is created by `scripts/migrate_add_vlan_layout_record.py`. On a
database that already holds student pairs, the portal refuses to start until
that migration has seeded the layout those pairs were numbered under
(`docs/INTERNAL_VLAN_ROLLOUT.md`, section 2); a new database, or one with no
student pair, records the configured layout on its first start.

Templates with a `static_mac` can get a fixed address on every network of
one band, for example a domain controller at `.10` on each group-internal
network:

```
JUMPBOX_DHCP_RESERVATIONS="group-internal=02:00:00:00:00:01,dc,10"
```

Such a reservation works only on `net0`, gives every clone in the band the
same MAC, and holds its address with an infinite lease. Labs of several
machines use fixed lab addresses instead.

The Proxmox bridge must carry these VLANs (`bridge-vlan-aware yes`, with
`bridge-vids` including every tag in `VLAN_BANDS`, 100–500 by default), and so must the switch ports between nodes.

### Fixed lab addresses

See [Multi-machine labs](MULTI_MACHINE_LABS.md) for catalog keys, ordered
starts, the TCP readiness network path, and upgrade and rollback order.

`LAB_FIXED_HOSTS` (empty by default, which turns this off) names the host
numbers a lab machine may fix on its lab's internal network, for example
`10-29`. Set it to the same value in `scripts/site.env` and in the portal's
`.env`, as with `VLAN_BANDS`. It must sit below the DHCP pool
(`JUMPBOX_DHCP_START`, 50 by default), so a fixed address is never handed out
dynamically. With it set, `jumpbox_configure.sh` writes a second file,
`/etc/dnsmasq.d/jumpbox-lab-hosts.conf`; it does not change the pools in
`jumpbox.conf`, whose ranges are VLAN-scoped on every site. Without it, the
lab-hosts file is removed.

**MAC families.** The portal sets the MAC of a lab machine's NIC from three
families, all locally administered unicast with second octet `4c`. No other
MAC may use them while the setting is on:

| Family | MAC | Used for |
|---|---|---|
| fixed | `02:4c:DD:TH:TL:HH` | a machine with a fixed host number `HH` on internal VLAN `TH:TL` |
| member | `06:4c:DD:V2:V1:V0` | a machine without one in a lab with lab DNS; `V2:V1:V0` is its VMID |
| entry | `0a:4c:00:V2:V1:V0` | the entry NIC of such a machine |

`DD` is the host number of the lab's DNS server, or `00` without lab DNS.

**Reservations.** For every VLAN of the `internal` and `group-internal` bands
and every host `H` in the range, the file holds one reservation:

```
dhcp-host=02:4c:00:TH:TL:HH,02:4c:0a:TH:TL:HH,...,id:*,tag:vlanT,10.x.y.H,infinite
```

It lists every MAC that may hold that address: `DD = 00` and each `DD` in the
range. dnsmasq hands an address still leased to one listed MAC to another
listed MAC at once, so a redeployed lab gets its addresses on its first
request, even when the old guest never released them or the new one sends a
different client identifier (`id:*` ignores it).

**Lab DNS.** A lab that names a DNS server gives each of its machines a MAC
whose `DD` byte is that server's host number. For every internal VLAN and DNS
host `D`, the file sets `dhcp-option=tag:vlanT,tag:lab-dns-D,option:dns-server,10.x.y.D`.
The entry NIC of a dual-homed machine in such a lab gets an entry-family MAC,
and for every entry VLAN `E` the file sets
`dhcp-option=tag:vlanE,tag:lab-entry,option:dns-server` with no value, so that
reply carries no DNS server at all and the machine sends its queries through
the internal NIC to the lab's server. Ubuntu 24.04 and Windows Server 2022
were measured to configure no DNS server from such a reply. A lab without lab
DNS, and every ordinary machine, still gets the jumpbox as its DNS server.

**One trust zone per VLAN.** DHCP selects configuration; it does not
authenticate. Every reservation and option carries the tag of the VLAN it
serves (`tag:vlanT`, set from the interface the request arrived on). A MAC
copied from another VLAN can therefore select at most a lab DNS setting of
the VLAN it arrives on, pointing at that VLAN's own host, never the other
VLAN's reservation or DNS address. A guest can copy the MAC of another machine
on its own VLAN and take that machine's reservation or DNS setting. Machines
that share a VLAN (two labs of one owner, a staff lab beside a group's own)
are therefore one trust zone; workloads that need isolation from each other
need separate VLANs.

**Existing reservations.** With the setting on, `jumpbox_configure.sh` refuses
a `JUMPBOX_DHCP_RESERVATIONS` entry on the `internal` or `group-internal` band
whose host number is in the range, and any entry whose MAC is in a lab family.

**Size.** With the default bands and `10-29`, the file holds 8,281
configuration lines (4,020 reservations of 21 MACs each, 40 DNS tags, 4,020 DNS
options, one entry tag and 200 entry options) plus a few comments, about
2.0 MB. Measured on dnsmasq 2.91 with that file, `dnsmasq --test` takes about
26 ms, a restart about 0.1 s, and 50 known clients get their lease in about
130 ms. A wider range grows the file fast; `2-49` would be about 9 MB.

**What an apply does.** The dry run prints the file's line count and SHA-256
instead of a diff, and lists every lease it would retire. `--apply` then, as
part of the dnsmasq transaction described under "Behaviour to know":

1. tests everything the dnsmasq service will load, with the new file in
   place. Nothing is installed if it fails;
2. installs the file (mode 0644), or removes it when the setting is empty;
3. stops dnsmasq, and once it is confirmed stopped removes from
   `/var/lib/misc/dnsmasq.leases` every lease on a fixed address whose MAC is
   not one of that address's MACs, replacing the file in one step;
4. starts dnsmasq and requires it active under a new process within 10
   seconds, or restores the previous files and lease file and starts dnsmasq
   on them;
5. prints `lab network fingerprint: <sha256>`, the SHA-256 of the installed
   file.

**Activation.** The portal refuses fixed addresses and lab DNS until it has
recorded that fingerprint: it renders the same file from its own `VLAN_BANDS`
and `LAB_FIXED_HOSTS` and accepts only a matching one. Apply the jumpbox
first, then set the portal's `.env`, then activate in a one-off container:

```bash
export PROXMOX_AUDIT_USER=<audit-user>@pve PROXMOX_AUDIT_TOKEN_ID=<token-name>
read -rs PROXMOX_AUDIT_TOKEN_SECRET && export PROXMOX_AUDIT_TOKEN_SECRET
docker compose -f <PORTAL_COMPOSE> run --rm -e PROXMOX_AUDIT_USER \
    -e PROXMOX_AUDIT_TOKEN_ID -e PROXMOX_AUDIT_TOKEN_SECRET vm-automation \
    python scripts/accept_lab_network.py <sha256>            # dry run, then --apply
```

It also reads the whole cluster, and refuses while:

- its credential cannot see the whole cluster. Proxmox lists only the guests a
  credential has `VM.Audit` on and hides `mac_prefix` without `Sys.Audit` on
  `/`. The script requires `Sys.Audit` on `/` (no propagation needed) and
  `VM.Audit` on `/vms` with propagation to every guest.
  The portal's own token normally has neither, and must not be widened for
  this. Create a one-off read-only token instead (for example a user with the
  `PVEAuditor` role on `/`, propagated), pass it through the three
  `PROXMOX_AUDIT_*` variables as above, and delete it afterwards. Without
  them the script uses the portal's token and refuses with this explanation;
- the datacenter sets no `mac_prefix` (new NICs would get random locally
  administered MACs, which can fall in a lab family), or one that overlaps a
  lab family;
- any guest or template NIC, in its running or its pending configuration,
  uses a lab MAC.

Changing `VLAN_BANDS` or `LAB_FIXED_HOSTS` on either side requires both steps
again, after destroying any guests that still use a lab-family MAC. Never
change the jumpbox side alone: lab machines would then get pool addresses,
and a lab with a fixed address but no readiness check could come up on the
wrong one.

**Moving from a `static_mac` reservation.** An infinite lease left by the old
reservation would keep its address from the new one, which is why an apply
retires such leases. In order:

1. destroy every lab that uses the old reservation;
2. give its machines `address: <host>` in the catalog and remove `static_mac`;
3. remove the reservation from `JUMPBOX_DHCP_RESERVATIONS`;
4. set `LAB_FIXED_HOSTS` and run `jumpbox_configure.sh --apply`;
5. activate in the portal (`scripts/accept_lab_network.py`).

## 1. Create the VM

A staging jumpbox puts `JUMPBOX_TRUNK_BRIDGE` on an isolated bridge; see `docs/STAGING.md`.

Set the provisioning values in `scripts/site.env`: `JUMPBOX_NODE`,
`JUMPBOX_STORAGE`, `JUMPBOX_VMID`, `JUMPBOX_SSH_PUBKEY`, and if they differ
from the defaults, the bridge, the management VLAN, the cloud image and the VM
shape. Choose a VMID outside the range the portal allocates. Then, on that
node:

```bash
scp scripts/site_env.sh scripts/site.env scripts/jumpbox_provision.sh root@node1:/root/jumpbox/
ssh root@node1 /root/jumpbox/jumpbox_provision.sh            # prints the qm commands
ssh root@node1 /root/jumpbox/jumpbox_provision.sh --apply
```

The VM gets 2 cores, 4 GB RAM and a 32 GB disk by default. Its disk is the
Ubuntu 24.04 cloud image resized before first boot, and cloud-init grows the
root filesystem into all of it. Do not install from the Ubuntu ISO with its
default storage layout: that installer gives the root LV only half the volume
group. A jumpbox built that way has run out of disk, and dnsmasq then could not
write its lease file. `jumpbox_configure.sh` grows such a root into the free
space (`lvextend -r -l +100%FREE`). If the disk is already 100% full, free
some space first (`journalctl --vacuum-size=200M`), because LVM needs room for
its metadata backup.

The script refuses to run on any node other than `JUMPBOX_NODE`, and it never
touches an existing VMID.

## 2. Configure routing and DHCP

Copy the scripts to the VM and run a dry run. It prints a diff of every file
it would write and every command it would run. Only generated files that
hold no secret (sysctl, dnsmasq, the nftables tables and units, the sshd
drop-in, the monitoring files) are shown as a diff. Any other file, such as
the netplan file (mode 0600, which can hold Wi-Fi passwords), is reported
only as a new file, a content change or a mode change, never with its
content:

```bash
scp scripts/site_env.sh scripts/site.env scripts/jumpbox_configure.sh scripts/jumpbox_netgen.py \
    ubuntu@<jumpbox-mgmt-address>:jumpbox/
ssh -t ubuntu@<jumpbox-mgmt-address> sudo jumpbox/jumpbox_configure.sh
ssh -t ubuntu@<jumpbox-mgmt-address> sudo jumpbox/jumpbox_configure.sh --apply
```

It writes:

| File | Content |
|------|---------|
| `/etc/netplan/60-jumpbox-vlans.yaml` | management NIC on DHCP; trunk NIC unaddressed; one `vlan<N>` per lab VLAN with its `.1/24` |
| `/etc/dnsmasq.d/jumpbox.conf` | `interface=vlan*` with `bind-dynamic`; `no-dhcp-interface` for the management NIC; `no-resolv` plus `JUMPBOX_DNS_UPSTREAM`; one `dhcp-range` per VLAN, scoped to that VLAN's interface (`tag:vlan<N>`) so a client cannot ask for another VLAN's subnet (DHCP option 118) and get an address from its pool |
| `/etc/systemd/system/dnsmasq.service.d/60-jumpbox-limits.conf` | `LimitNOFILE=65536`: dnsmasq opens a UDP and a TCP DNS socket for each VLAN's IPv4 and IPv6 link-local address, about 1,600 for the full band string, and fails with "Too many open files" at systemd's default soft limit of 1,024 |
| `/etc/sysctl.d/90-jumpbox-router.conf` | `rp_filter=2` (forwarding is the lab egress unit's) |
| `/etc/nftables.d/jumpbox-lab-egress.nft`, `/etc/systemd/system/jumpbox-lab-egress.service` | the lab egress table; its unit switches IP forwarding on only once the table has loaded (below) |
| `/etc/jumpbox/tailnet-protection.json` | read, never written, by `jumpbox_configure.sh`: the protected VLANs and staff exemptions that `apply_headscale_policy.sh --apply` installs (below) |

Behaviour to know:

- **Interfaces.** The management NIC is the one that holds the default route,
  and the trunk is the only other physical NIC. Set `JUMPBOX_MGMT_IF` and
  `JUMPBOX_TRUNK_IF` if the script cannot tell. Proxmox's cloud-init may name
  the NICs `eth0`/`eth1` rather than `ens18`/`ens19`.
- **netplan try.** A changed netplan file is applied with
  `netplan try --timeout 120`. Run the script from an interactive SSH session
  on the management address and press Enter once you have confirmed you still
  have access; if you lose access, the change reverts by itself. Without a
  terminal the script refuses. `--no-try` uses `netplan apply` instead, with
  no automatic revert. After either command, the script waits for every lab
  VLAN interface to have its configured IPv4 gateway, with a timeout of 30
  seconds plus 0.05 seconds per VLAN. It also checks that the live
  systemd-networkd files match the newly generated configuration. If either
  check fails, the script restores the netplan file it changed (or removes
  it if it was new), runs `netplan apply` on the restored configuration,
  and exits with an error.
- **Validation first.** Before writing the network file, the script runs
  `netplan generate` against a copy of the YAML files in `/lib/netplan`,
  `/etc/netplan`, and `/run/netplan`. dnsmasq is checked with `dnsmasq --test`
  on everything its service will load, with the
  service's own options: `/etc/dnsmasq.conf` (or the `--conf-file` in
  `DNSMASQ_OPTS`), every file it includes, the `CONFIG_DIR` of
  `/etc/default/dnsmasq` (normally `/etc/dnsmasq.d`) and `DNSMASQ_OPTS`, all
  staged with the new files in place. A plain `dnsmasq --test` reads neither
  `/etc/dnsmasq.d` nor those options. The check also refuses when the service
  would not read the files this script writes.
- **A first install starts nothing untested.** The script installs
  `dnsmasq-base` first, which ships the binary and no service, tests the
  configuration, writes it, then installs the `dnsmasq` package with its start
  held (a `policy-rc.d` that answers 101 for the duration, which the package's
  `deb-systemd-invoke` honours), tests again with the package's files, and
  starts dnsmasq itself.
- **dnsmasq restarts or everything goes back.** A change that affects dnsmasq
  (its files, the unit drop-in, netplan, the leases) ends with
  `systemctl stop dnsmasq` and `systemctl start dnsmasq`. dnsmasq must then be
  active under a new main PID within 10 seconds. If the stop fails, the
  apply stops before it touches the lease file. If anything fails from the
  first write to that confirmation, every file the run wrote for dnsmasq
  (configuration, lab-hosts file, unit drop-in, netplan file, lease file) is
  restored, the drop-in reloaded, the old network applied again, and a dnsmasq
  that was running before is started on the old files. The script then exits
  with an error that says whether dnsmasq is running.
- **One owner.** The script refuses if another netplan file already defines
  VLANs on the trunk, or if `/etc/dnsmasq.conf` or another file in
  `/etc/dnsmasq.d` configures DHCP ranges or listening. Two definitions of
  the same VLAN collide.
- **Idempotent.** A second `--apply` reports every file unchanged and runs
  nothing.
- **DNS is not exposed.** dnsmasq answers only on lab VLAN interfaces, so it
  is not a resolver on the management LAN or the tailnet, and it leaves
  systemd-resolved's stub listener alone.

### Lab egress: routed lab traffic leaves only to the tailnet

The jumpbox forwards whatever a lab VM hands it, and it does no NAT. Without a
filter, a lab VM can send packets through the jumpbox's management NIC into
the management LAN, the Proxmox API and the internet. Their replies usually
find no way back, but the packets arrive: on staging, a lab VM's SYNs to the
Proxmox API port and its NTP and HTTPS traffic were captured leaving the
jumpbox. The Headscale policy cannot stop this, since the traffic never
touches the tailnet.

So every `--apply` installs `inet jumpbox_lab_egress`, with its own oneshot
unit `jumpbox-lab-egress.service`. **The unit owns IP forwarding:** it runs
after `systemd-sysctl.service` and before the network, switches both
forwarding sysctls off, loads the table, and switches them on only when the
load succeeded (`ExecStartPost` runs only after a successful `ExecStart`).
Stopping it switches them off. No sysctl file sets forwarding, so a failed
load leaves the jumpbox forwarding nothing. It needs `nft`: `--apply`
refuses without it, and the dry run notes it. The table has a forward hook
at priority -10, policy accept, and these rules:

```
iifname "tailscale0" oifname @tailnet_internal ip saddr @tailnet_staff_v4 accept
iifname "tailscale0" oifname @tailnet_internal ip6 saddr @tailnet_staff_v6 accept
iifname "tailscale0" oifname @tailnet_internal counter drop
iifname @tailnet_internal oifname "tailscale0" ip daddr @tailnet_staff_v4 ct direction reply ct state established,related accept
iifname @tailnet_internal oifname "tailscale0" ip6 daddr @tailnet_staff_v6 ct direction reply ct state established,related accept
iifname @tailnet_internal oifname "tailscale0" counter drop
iifname "vlan*" oifname "vlan*" return
iifname "vlan*" oifname != "tailscale0" counter drop
```

Routed lab traffic may go only to the tailnet; everything else that enters on
a lab VLAN is counted and dropped. Lab VMs have no egress except the student's
tailnet: no lab needs outbound internet during a lab session, and build-time
package installs happen in the image builder, not in a lab session. Name
lookups still work, because dnsmasq on the jumpbox answers them (input, not
forwarding). VLAN-to-VLAN traffic is not this table's business: `return` ends
its chain, and the separate VLAN isolation table below (`--isolate-vlans`, J2)
decides it. The jumpbox's own DHCP and DNS are untouched.

**The tailnet never reaches a group or KOTH internal network directly
(Proxmox).** Traffic between `tailscale0` and the VLANs in the set
`tailnet_internal` is counted and dropped in both directions. Players reach a
group's or KOTH game's internal network by pivoting through a host they hold
on its entry network, which is VLAN-to-VLAN traffic (or the entry host's own
second NIC), not tailnet traffic. This backs up the Headscale policy, which
grants groups and KOTH games their entry network only.

The set is not configured on the jumpbox. `scripts/apply_headscale_policy.sh
--apply` derives it from the portal's real assignments, every group's and
non-ended KOTH game's internal VLAN wherever it lies, and installs it as
`/etc/jumpbox/tailnet-protection.json` together with the rendered table;
`jumpbox_configure.sh` renders the table from that same file and refuses to
run without it or with a malformed one. On a new jumpbox, before the first
policy apply, write `{"vlans": [], "staff_ips": []}` there.

The exceptions (`tailnet_staff_v4` and `tailnet_staff_v6`) come from
`JUMPBOX_TAILNET_STAFF_IPS` in the operator's `scripts/site.env`: single
tailnet addresses only, never a network, and each must be a live Headscale
node of a user who is not on the roster, or the apply script refuses. List the
staff devices that need the internal networks and **the portal host's tailnet
address when you run KOTH**, because its service probes and beacon claims
reach every box, internal ones included. Empty means no exemption. The
exemption covers connections the staff address starts: a host on an internal
network can answer them but cannot open a connection to a staff address, so a
player there cannot reach the services on a staff device or on the portal
host. This also cuts off a connection such a host opened before the rule was
loaded. The exemption only stops the jumpbox dropping that address's traffic; the
Headscale policy must also grant it the lab networks, so the device's user
(for the portal host, a dedicated non-roster user such as `portal@`) must be
in the base policy's `group:staff`, and the device must accept routes
(`tailscale up --accept-routes`). After `apply_headscale_policy.sh --apply`,
check that `headscale policy get` lists that user under `group:staff`.

```bash
# scripts/site.env, on the operator workstation
JUMPBOX_TAILNET_STAFF_IPS="100.64.0.10,100.64.0.11"   # staff device, portal host
```

**Protected networks require a staff-only jumpbox.** A student who can log in
to the jumpbox, or reach a proxy running on it, sends traffic from the
jumpbox itself: outside its forward hook and with no entry host at all. So
while any VLAN is protected, `apply_headscale_policy.sh` refuses unless the
jumpbox has the staff-only SSH filter (below), the filter admits no roster
device, and nothing but `sshd`, `dnsmasq`, `tailscaled` and the host's own
resolver listens on a non-loopback address (systemd, pid 1, may share an
`sshd` listening socket: that is `ssh.socket` activation, the Ubuntu 24.04
default). Turn on `--ssh-staff-only` before
enabling group or KOTH labs, and never run a proxy or a student login service
there. The portal refuses Proxmox group and KOTH deploys unless the apply
script has recorded their internal VLANs and the live jumpbox protection
has been checked in the last eleven minutes. Keep the Headscale watchdog
running to renew that check (below).

**Verify:** from a lab VM, a ping to the management gateway gets no reply,
and the counter in `sudo nft list table inet jumpbox_lab_egress` rises. From
a student device, a group internal address does not answer and the
`tailnet_internal` drop counter rises.
Because the jumpbox does no NAT, a missing reply alone proves nothing; the
counter does, as does an empty `sudo tcpdump -ni <mgmt-if> src <lab-vm-address>`.

A lab VM can still reach the jumpbox itself (ping, and SSH on any of its
addresses), which is input, not forwarding. `--ssh-staff-only` (below) closes
SSH to everyone but staff; a changeover turns it on, and protected group or
KOTH networks require it.

**Reload, never restart** the unit (as for VLAN isolation below). Before a
rollback, pause access, drain group and KOTH labs, and wait for in-progress
deploys to finish. Run `scripts/apply_headscale_policy.sh
--invalidate-protection` on the operator host. Do not proceed unless it
succeeds. Then `sudo systemctl disable --now jumpbox-lab-egress.service`
deletes the table (ExecStop). The portal refuses group and KOTH deploys
until `scripts/apply_headscale_policy.sh --apply` restores and verifies
protection. See `docs/INTERNAL_VLAN_ROLLOUT.md`, sections 8 and 9, for
rollback and access checks.

### Adopting a jumpbox that was built by hand

A hand-built jumpbox usually keeps its VLANs in its own netplan files and its
DHCP ranges in `/etc/dnsmasq.conf`, so the dry run reports them as conflicts.
Read the dry-run diff first. In a quiet window, from an interactive session on
the management address:

```bash
sudo mkdir -p /root/jumpbox-before && sudo cp -a /etc/netplan /etc/dnsmasq.conf /etc/dnsmasq.d /root/jumpbox-before/
sudo mv /etc/netplan/<hand-built-vlan-files>.yaml /root/jumpbox-before/
sudo sh -c ': > /etc/dnsmasq.conf'
sudo jumpbox/jumpbox_configure.sh --apply       # netplan try: confirm within 120 s
```

Run the `mv` immediately before `--apply`: until the new file is in place, a
reboot would come up without the VLANs. If the apply rolls back, the lab VLANs
stay down until you move the hand-built files back and run `sudo netplan apply`.
If the hand-built file also defined the management NIC, the generated file
defines it too. Leases survive the dnsmasq restart because they are kept in
`/var/lib/misc/dnsmasq.leases`. If a
hand-built config differs from the plan above, for example a pool ending at
`.255` or ranges for VLANs that have no interface, the dry-run diff shows the
difference for the dnsmasq file. For the netplan file it says only that the
content changes; compare the content yourself, in a private terminal, with
`sudo diff /root/jumpbox-before/netplan/<file>.yaml <(python3 jumpbox/jumpbox_netgen.py netplan --bands "$VLAN_BANDS" --mgmt-if <mgmt> --trunk-if <trunk>)`.

## 3. Join Headscale as the subnet router

Run the network part (`--apply` without `--tailscale`) first, from an
interactive session, so that `netplan try` can be confirmed. Then pipe a
tagged pre-auth key straight from Headscale into the script's stdin, from the
operator workstation, so that the key is never printed to a terminal, kept
in shell history, or put on a command line:

```bash
# The user must be one that tagOwners lets own tag:jumpbox. sudo -n: the
# jumpbox account needs passwordless sudo, because stdin carries the key.
ssh <headscale-host> "cd <headscale-dir> && docker compose exec -T headscale \
    headscale preauthkeys create --user <infrastructure-user-id> --expiration 1h --tags tag:jumpbox" \
  | ssh ubuntu@<jumpbox-mgmt-address> sudo -n jumpbox/jumpbox_configure.sh --apply --tailscale --authkey-stdin
```

Without passwordless sudo, create the key on the Headscale host and paste it
at the hidden prompt of
`sudo jumpbox/jumpbox_configure.sh --apply --tailscale --authkey-stdin`, run
from an interactive session on the jumpbox. That prints the key on the
Headscale host's terminal, so do not record that session. stdin is the only
way in: the script refuses `JUMPBOX_TS_AUTHKEY` in its environment, since a
key there has passed through a command line (sudo's argv and log, the shell's
history). Never put the key in `site.env`.
The script installs Tailscale (snap) and writes the key to a mode-0600 file in
one fixed directory, `jumpbox-ts-authkey/` (mode 0700) in `JUMPBOX_TS_KEY_DIR`,
else in `/var/snap/tailscale/common` for the snap, else in `/run`. That
directory and every directory above it must be owned by root and writable by
no one else, or the script refuses. `tailscale up --auth-key=file:<path>`
reads the file, and the script deletes it when it exits, even after a
failure, an interrupt or a dropped session. Each `--apply --tailscale` holds
the directory's lock (`flock`) for the whole join, so two runs never overlap,
and first removes key files an interrupted run left behind (only regular
files named as the script names them). It joins with:

```
--login-server=$HEADSCALE_URL --advertise-routes=<one /24 per VLAN in VLAN_BANDS>
--snat-subnet-routes=false --stateful-filtering=false
```

The tag comes from the key. Headscale 0.29 refuses to register a node that
also requests it with `--advertise-tags` (`requested tags [tag:jumpbox] are
invalid or not permitted`).

**Joining again a jumpbox that joined with `--advertise-tags`** (the script
did so up to 2.2.1): log it out first (`sudo tailscale logout`), then run the
script with a new tagged key, as in "Tagging a jumpbox that joined untagged"
below. The saved tag request is then replaced. If `tailscale up` still answers
that it needs all non-default flags mentioned, run it by hand with `--reset`
and the complete settings above plus `--auth-key=file:<path>` and, if you set
one, `--hostname`: `--reset` returns every option you leave out to its
default.

With `--snat-subnet-routes=false`, lab VMs see each student's tailnet address
rather than the jumpbox's address. Return traffic to `100.64.0.0/10` must
therefore route back through the jumpbox, which it does because the jumpbox is
every lab VLAN's gateway. If the jumpbox is already running on the tailnet,
the script re-asserts the routes, SNAT and filtering settings with
`tailscale set` (or does nothing when they already match) and needs no key.
For the same reason it ignores any key it is given: it cannot change the tags
of a node that is already running (see "Tagging a jumpbox that joined
untagged" below).

**Why one route per VLAN, not `10.0.0.0/8`.** Headscale sends a client every
advertised route that overlaps a network the policy grants it (`ReduceRoutes`
in Headscale v0.27). A `10.0.0.0/8` route therefore lands whole in the
client's route table (on Linux, table 52, which `ip rule` 5270 consults
before the main table) and shadows the route a student adds for a pivot
tunnel to an internal network: the traffic goes to the VPN instead and is
dropped. With one `/24` per VLAN, a client receives only the routes of the
networks the policy grants it, and staff (`*:*`) receive all of them. The
list follows `VLAN_BANDS` (`python3 scripts/jumpbox_netgen.py routes --bands
"$VLAN_BANDS"` prints it): 401 routes for the default bands, which
Headscale v0.27.1 and Tailscale v1.102.3 handle (measured: all 401
auto-approved and served). `JUMPBOX_TS_ROUTES` is no longer read; the script
refuses to run while it is set.

Create the key with `--tags tag:jumpbox` so the jumpbox uses the
tag's policy rather than the enrolling user's access. On Headscale 0.29,
verify that `headscale nodes list -o json` shows `tag:jumpbox` in `tags`
for the expected node ID. The tagged node is not owned by the enrolling
user.

Approve the routes in Headscale. Headscale 0.26 and later:

```bash
headscale nodes list-routes
headscale nodes approve-routes --identifier <jumpbox-node-id> \
  --routes "$(python3 scripts/jumpbox_netgen.py routes --bands "$VLAN_BANDS")"
```

`approve-routes` replaces the node's approved list, so this also withdraws an
earlier `10.0.0.0/8` approval. Older versions use `headscale routes list` and
`headscale routes enable -r <id>`. Alternatively, add an `autoApprovers` entry
to the policy so that a rebuilt jumpbox is approved without a manual step. An
autoApprovers prefix approves every advertised route inside it, so the
covering entry approves each per-VLAN `/24`:

```json
"autoApprovers": { "routes": { "10.0.0.0/8": ["tag:jumpbox"] } }
```

### Tagging a jumpbox that joined untagged

A jumpbox that joined with an untagged key stays untagged, and
`jumpbox_configure.sh --apply --tailscale` cannot change that: on a node whose
Tailscale is already running it only re-asserts the routes, SNAT and filtering
settings (or does nothing when they already match) and never reads a key, so no
key you pass it makes the node tagged. Check, on the jumpbox:

```bash
sudo tailscale status --json | python3 -c 'import json, sys; s = json.load(sys.stdin)["Self"]; print(s.get("Tags"), s["PublicKey"], s["TailscaleIPs"])'
```

`['tag:jumpbox']` is correct. `None` means the node is untagged. Fix it in
place on the Headscale host; re-enrolling is the fallback.

**In place (the default; the jumpbox stays on the tailnet).** Headscale 0.29
uses `headscale nodes tag --identifier <node-id> --tags <tags>`, where
`<tags>` is a comma-separated list. Supply every tag the node must carry.

1. Find the node ID, and prove it is the jumpbox. `headscale nodes list -o json`
   lists every node: take the one whose `node_key` equals the `PublicKey`
   printed above and whose `ip_addresses` match `TailscaleIPs`. A name alone
   is not enough; tagging the wrong node changes its access.
2. `headscale nodes tag --identifier <jumpbox-node-id> --tags tag:jumpbox`.
   `tag:jumpbox` must be in the policy's `tagOwners`.
3. Verify on Headscale: `headscale nodes list -o json` shows `tag:jumpbox` in
   that node's `tags`, the node is online, and `headscale nodes
   list-routes --identifier <jumpbox-node-id>` still serves every `/24`.
4. Verify on the jumpbox: the command above prints `['tag:jumpbox']`. The
   client learns it from the next network-map update, usually within seconds;
   if it still prints `None` after a minute, run `sudo tailscale status --json`
   again before concluding anything, and treat Headscale's `tags` as
   the authoritative record.
5. Run `scripts/headscale_peer_watchdog.sh` once, and the site's student-access
   check (`docs/INTERNAL_VLAN_ROLLOUT.md`, "Run the access check after every
   change"): a policy that treats the node as tagged can change what it may
   reach and who may reach it.

**Fallback: re-enroll.** Use it only when tagging in place is not possible.
The tag is applied when the node joins, so the node has to leave the tailnet
and join again with a tagged key, and **from the logout until its routes are
served again every lab is unreachable over the VPN**, even though the node may
show online earlier: students reach labs only through the routes. Do it in a
window that drains individual labs as well as group and KOTH deployments (ending
group and KOTH games does not stop individual access), with new deployments
disabled by your own site procedure, from the console or a session on the
management address, not over the tailnet.

1. Record what the jumpbox advertises and what is approved:
   `sudo tailscale debug prefs | grep -A8 AdvertiseRoutes` on the jumpbox
   and `headscale nodes list-routes` on the Headscale host. During a
   changeover that has not yet reached `docs/INTERNAL_VLAN_ROLLOUT.md` section
   9 step 4, that is `10.0.0.0/8`: it must be advertised and approved again
   after the rejoin (step 5 below), because the script's own join advertises
   only the per-VLAN list.
2. Have a tagged pre-auth key ready to create as in section 3 above
   (`headscale preauthkeys create --user <infrastructure-user-id> --expiration
   1h --tags tag:jumpbox`), piped into step 4 so that it is never printed.
3. On the jumpbox, log out: `sudo tailscale logout`. `sudo tailscale status
   --json` must then report a `BackendState` other than `Running` (for
   example `NeedsLogin`), which is what makes the script run `tailscale up`.
4. Join again with the tagged key, which the script reads from stdin, as in
   section 3 above (piped from Headscale, or pasted at the hidden prompt of
   `sudo jumpbox/jumpbox_configure.sh --apply --tailscale --authkey-stdin`).
5. Restore the route transition to where it was. If step 1 recorded the
   aggregate, advertise it beside the per-VLAN list, as the section 9 step 4
   staging does: `sudo tailscale set --advertise-routes="10.0.0.0/8,$(python3
   jumpbox/jumpbox_netgen.py routes --bands "$VLAN_BANDS")"`. Approve the
   routes on the new node (a new node starts with none approved, unless
   `autoApprovers` covers them): `headscale nodes approve-routes --identifier
   <new-node-id> --routes "<the advertised list>"`. The aggregate is withdrawn
   later, by that staging, and not here.
6. Verify. On Headscale, the new node's `tags` contains `tag:jumpbox`
   and `headscale nodes list-routes` shows every route you advertised as
   approved and served; on the jumpbox, the command above prints
   `['tag:jumpbox']`. Run `scripts/headscale_peer_watchdog.sh` once, then the
   student-access check; only then reopen deployments. If Headscale still lists
   the earlier, untagged record of the jumpbox beside the new one, delete the
   untagged one (`headscale nodes delete --identifier <old-node-id>`) after
   confirming the tagged one is online and serves its routes.

### Headscale peer watchdog

Headscale v0.27.1 can leave the jumpbox with no peers: once after a policy
reload and once after the jumpbox's Tailscale reconnected (staging). The
jumpbox then routes for nobody, and no student reaches any lab, until Headscale
restarts. `scripts/apply_headscale_policy.sh --apply` checks for this after
every reload. A reconnect can happen at any time, though: a jumpbox reboot,
a Tailscale upgrade, or a network blip. `scripts/headscale_peer_watchdog.sh`
runs the same check on a timer and never writes or reloads the policy.
It also compares the jumpbox's protection file and both active firewall
tables (`jumpbox_lab_egress`, including `tailnet_internal`, and
`jumpbox_ssh`) with the last successful apply. It checks listening sockets
and verifies that the SSH filter does not admit roster devices. The portal
does not need SSH access.
The peer check covers every roster device and every node holding a
`JUMPBOX_TAILNET_STAFF_IPS` address: the portal host was once left out of the
jumpbox's peers the same way (staging), and its KOTH probes then saw every
service closed. The journal gets only how many devices are missing, since a
device name carries the student's login; set `HEADSCALE_WATCHDOG_VERBOSE=1` in
`scripts/site.env` to name each one.

- If every one of those devices is a peer of the jumpbox, it logs `ok` and exits 0.
- If the jumpbox's Tailscale is not `Running`, it logs that and exits 1
  without touching Headscale, since a restart cannot fix it.
- If devices are missing, it restarts Headscale once and checks again.
  While the Headscale roster lock (`<HEADSCALE_DIR>/.rotate.lock`) is held,
  it instead logs that the restart was deferred and exits 1 without starting
  the restart interval.
  It restarts at most once per `HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL`
  seconds (default 1800). Within that interval a still-missing device only
  logs an error and exits 1, so a fault that a restart cannot fix never turns
  into a restart loop. A healthy run ends the interval, so a new fault after
  a recovery (a jumpbox reboot, say) is repaired at the next run. The time of
  the last restart is kept in `HEADSCALE_WATCHDOG_STATE` (default
  `~/.local/state/headscale-peer-watchdog/last-restart`).
- Without the proxmox backend it logs that the check is skipped.

It reads the same `scripts/site.env` as the policy script (`PORTAL_HOST`,
`PORTAL_APP_CONTAINER`, `HEADSCALE_HOST`, `HEADSCALE_DIR`, `JUMPBOX_SSH`), so
run it on the operator host that runs that script. Use a separate jumpbox
SSH account for the watchdog. The privileged operator's `--apply` installs
`/usr/libexec/jumpbox-protection-state`, owned by root with mode `0755`.
On the jumpbox, add this sudoers entry with `visudo` (replace `watchdog`
with the jumpbox SSH account):

```sudoers
watchdog ALL=(root) NOPASSWD: /usr/libexec/jumpbox-protection-state ""
```

The `""` limits the command to no arguments. Do not grant the watchdog
account unrestricted sudo. It also needs to run `tailscale status --json`
without sudo. Use `JUMPBOX_SSH=watchdog@<jumpbox>` in a separate private
site environment for the timer if the apply uses a different account.

As a systemd timer every 5 minutes, with `<checkout>` the repository
checkout and `<user>` the local account whose SSH keys reach the three
hosts:

```ini
# /etc/systemd/system/headscale-peer-watchdog.service
[Unit]
Description=Restart Headscale once if the jumpbox has lost its roster peers
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=<user>
Environment=SITE_ENV_FILE=<checkout>/scripts/site.env
ExecStart=<checkout>/scripts/headscale_peer_watchdog.sh
```

```ini
# /etc/systemd/system/headscale-peer-watchdog.timer
[Unit]
Description=Check the jumpbox's Headscale peers every 5 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=5min
AccuracySec=10s

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now headscale-peer-watchdog.timer
systemctl list-timers headscale-peer-watchdog.timer       # next run within 5 minutes
journalctl -u headscale-peer-watchdog.service -n 20        # "ok: the jumpbox lists every roster device as a peer."
```

A failed run leaves the service `failed`, which `systemctl --failed` and
unit-failure alerts show. Read the journal to distinguish a peer failure
from a protection failure. If the protection cannot be read, restore
connectivity or the reader, then run `scripts/headscale_peer_watchdog.sh`.
A matching check reopens deployments. If the file, a firewall table or the
listening-socket check differs, correct it and run
`scripts/apply_headscale_policy.sh --apply`. If the watchdog cannot update
the portal, the last check expires after eleven minutes. An unplanned
change can go undetected between checks. Always invalidate before a
planned rollback. The check does not stop already running labs.

The watchdog reports an apply that has not finished after 30 minutes. If
the apply has stopped, use `--invalidate-protection` and then `--apply` to
retry. Do not do this while another apply is still running.

## Recommended security settings

### Headscale ACL: each student reaches only their own labs

`config/headscale-acl.example.json` gives every member (`autogroup:member`)
`autogroup:self`, `tag:jumpbox:*` and the hosts and ranges it lists. Routed
traffic is matched against its destination (`10.x.x.x`), not against the
router's tag, so the policy is
where per-student access is decided. `scripts/apply_headscale_policy.sh`
renders it from the portal (dry run by default, `--apply` to install): each
roster login reaches only its own entry and internal networks, its groups'
entry networks and the running KOTH arenas' entry networks, on Proxmox and on
every enabled cloud; group and KOTH internal networks are reached only by
pivoting through a host on the entry network. It keeps every
rule of your base policy except the blanket rule whose `src` is exactly
`["autogroup:member"]`, which it cuts down to its `autogroup:self`
destinations (students keep reaching their own devices), so a rule like
this one becomes `"dst": ["autogroup:self:*"]`:

```json
{
  "action": "accept",
  "src": ["autogroup:member"],
  "dst": ["autogroup:self:*", "10.0.0.0/8:*"]
}
```

Any other rule whose `src` includes `autogroup:member` or `*` must grant
only `autogroup:self`; the render refuses a base policy that has one. Keep
the staff rule, and any infrastructure access, as explicit rules in the
base file. `docs/CLOUD_BACKENDS.md` ("Apply the Headscale policy") has the
procedure, when to re-run it, and the rollback. Test with one student before
applying it to everyone.

### Key-only SSH

```bash
sudo jumpbox/jumpbox_configure.sh --apply --ssh-keys-only
```

This writes `/etc/ssh/sshd_config.d/10-jumpbox-keys-only.conf`
(`PasswordAuthentication no`, `KbdInteractiveAuthentication no`). sshd keeps
the first value it reads, so the file sorts before `50-cloud-init.conf`. The
script refuses unless `JUMPBOX_ADMIN_USER` (default: the sudo user) has an
authorized key, and unless that key file and its `.ssh` directory are not
group- or world-writable, which would make sshd ignore them. It checks the
result with `sshd -t` before reloading, and with `sshd -T` afterwards. Keep
your current session open until a new key login works.

Students with jumpbox accounts must have keys before you turn this on. Most
courses use no jumpbox accounts at all (below).

### Staff-only SSH

Students route *through* the jumpbox and never log in to it, yet without this
step SSH answers every tailnet device and every lab VLAN. A Headscale ACL
cannot fix that on its own: the jumpbox's gateway addresses (`10.x.x.1`) sit
inside each VLAN's advertised `/24`, so a student's SSH to their own gateway
is matched as routed traffic to their own network, which the policy has to
allow. Close the port on the jumpbox itself:

```bash
# scripts/site.env: staff tailnet addresses, IPv4 and IPv6 mixed
JUMPBOX_SSH_STAFF_IPS="100.64.0.10,fd7a:115c:a1e0::a"
sudo jumpbox/jumpbox_configure.sh --ssh-staff-only            # dry run: shows the diff
sudo jumpbox/jumpbox_configure.sh --apply --ssh-staff-only
```

This writes `/etc/nftables.d/jumpbox-ssh.nft` and
`/etc/systemd/system/jumpbox-ssh-filter.service` (a oneshot that loads the file
before the network and `ssh.socket`/`ssh.service`) and enables the unit. The
file is its own table, `inet jumpbox_ssh`, with an input hook at priority -10
and policy accept. It touches only SSH ports (`tcp dport 22`, or a set such as
`{ 22, 2222 }`), in this order: accept on
`lo`; accept on the management interface (`JUMPBOX_MGMT_IF`); accept on
`tailscale0` from the two staff sets (`staff_v4`, `staff_v6`); count and drop
everything else. Forwarding and ICMP are untouched, so students' routed
traffic keeps working. The script validates the ruleset with `nft -c -f`
before it changes anything, and refuses when `JUMPBOX_SSH_STAFF_IPS` is empty
and the management interface cannot be determined, since nobody could then log
in. An empty staff list otherwise leaves SSH on loopback and the management
interface only.

**Required before group or KOTH labs (Proxmox).** A student with a shell on
the jumpbox reaches every protected internal network from the jumpbox itself,
with no entry host. While any group or KOTH internal VLAN is protected,
`apply_headscale_policy.sh` checks the jumpbox and refuses unless this filter
is loaded, `JUMPBOX_SSH_STAFF_IPS` names no roster device, and no service other
than `sshd`, `dnsmasq`, `tailscaled` and the host resolver listens on a
non-loopback address. With `ssh.socket` activation, `ss` lists systemd (pid
1) beside `sshd` on each SSH socket; the check accepts that, and refuses
systemd on any socket `sshd` does not share, and any other process on a socket they share. The portal refuses Proxmox group and KOTH deployments
until that apply has passed.

**Ports.** The script collects every port sshd really listens on: the `port`
and `listenaddress host:port` lines of `sshd -T` (`0.0.0.0:2222`, `[::]:2222`;
a bare address means the `port` values apply) and the `ListenStream` entries of
`ssh.socket` (with socket activation sshd_config's `Port` is ignored). All of
them go into the rules. It fails closed: if sshd is installed but `sshd -T`
fails or reports no port, or `systemctl show ssh.socket` fails, `--apply`
refuses rather than assume 22 (a dry run warns). Only when neither sshd nor the
socket exists does it use 22. A listener on any port outside the rules would
bypass the filter, so **changing the SSH port requires re-running
`jumpbox_configure.sh --apply --ssh-staff-only`.**

**Requirements and lockout guard.** `--apply` needs `nft` (install the
`nftables` package) and always checks the ruleset with `nft -c -f` before
installing it. If you run it from an SSH session, the script takes the source
address from `SSH_CONNECTION` (it must be exactly `SRC SPORT DST DPORT`, valid
IPs and ports; IPv4-mapped IPv6 sources are folded to IPv4) and asks `ip route
get` which interface the route back leaves through. The session is kept only if
that is `lo`, the management interface, or `tailscale0` with a listed staff
source. If the interface cannot be determined, or the value is malformed, it
refuses. From the console, or if you can recover without SSH, pass
`--i-have-console`. Test a login from a listed device before closing your
console.

**Add a staff device:** append its tailnet addresses (`tailscale ip` on that
device) to `JUMPBOX_SSH_STAFF_IPS`, then `--apply --ssh-staff-only` again (or
`sudo systemctl reload jumpbox-ssh-filter.service` after editing the generated
file's sets, or `sudo nft -f /etc/nftables.d/jumpbox-ssh.nft`). Reload swaps
the table in one transaction, and a bad file leaves the old table in place.
**Never `systemctl restart` the unit**: stop deletes the table, so SSH is
unfiltered until start loads it again. The script uses `reload` on an active
unit, and a re-run enables or starts a disabled or stopped unit even if
its files already match.

**Roll back:**

```bash
sudo systemctl disable --now jumpbox-ssh-filter.service   # ExecStop deletes the table
```

This does not enable key-only SSH; that stays a separate choice
(`--ssh-keys-only`), which you cannot take while a staff account signs in with
a password.

### VLAN isolation

The jumpbox is every lab VLAN's gateway, so without this step a lab VM can
reach another student's lab VM on another VLAN by routing through it. The
Headscale policy cannot stop that: the traffic never leaves the jumpbox.
Traffic from a lab VLAN to anything else is the lab egress table's business
(section 2), which every `--apply` installs.

```bash
sudo jumpbox/jumpbox_configure.sh --isolate-vlans                         # dry run: shows the diff
sudo jumpbox/jumpbox_configure.sh --apply --no-try --isolate-vlans
sudo jumpbox/jumpbox_configure.sh --apply --no-try --isolate-vlans --allow-vlans 300-305
```

This writes `/etc/nftables.d/jumpbox-vlan-isolation.nft` and
`/etc/systemd/system/jumpbox-vlan-isolation.service` (a oneshot that loads the
file before IP forwarding is switched on and before the network, like the lab
egress unit) and enables the unit. The file is its own table,
`inet jumpbox_vlan_isolation`, with a forward hook at priority -10 and policy
accept, holding one rule: count and drop what enters **and** leaves through a
`vlan*` interface. Traffic between `tailscale0` and a VLAN (students, staff),
the jumpbox's own traffic, and traffic inside one VLAN, which never crosses
the jumpbox, are untouched. A group's entry and internal networks are joined
by the entry machine's second NIC, not by jumpbox routing, so group labs keep
working. The ruleset is checked with `nft -c -f` first, and the script
refuses when `nft` is missing. Have console or recovery access before the
first `--apply`; `--no-try` applies a pending netplan change without the
interactive `netplan try`.

**`--allow-vlans LIST`** (comma-separated tags and `first-last` ranges, tags
2-4094; only with `--isolate-vlans`) exempts those VLANs from the drop in
both directions: an exempt VLAN may exchange traffic with every lab VLAN. It
never opens the management side or the internet, which the lab egress table
keeps closed.
KOTH players arrive over the tailnet, which the table never touches, so set
it to the KOTH VLAN range only if KOTH boxes must reach each other across
VLANs, or team VLANs must reach the KOTH VLANs. Re-run with the new list
whenever the KOTH tags change; a run without `--allow-vlans` removes every
exemption.

**Verify:** from a student device, your own lab VM still answers; from a lab
VM, a VM on another VLAN does not, and the drop counter in
`sudo nft list table inet jumpbox_vlan_isolation` rises.

**Reload, never restart.** The script swaps a changed table with
`reload` on the active unit (ExecReload loads the new table in one
transaction). **Never `systemctl restart` the unit**: stop deletes the table,
so the VLANs are unisolated until start loads it again.

**Roll back:**

```bash
sudo systemctl disable --now jumpbox-vlan-isolation.service   # ExecStop deletes the table
sudo rm /etc/nftables.d/jumpbox-vlan-isolation.nft /etc/systemd/system/jumpbox-vlan-isolation.service
sudo systemctl daemon-reload
sudo nft list table inet jumpbox_vlan_isolation               # must fail: no such table
```

## Optional: Zeek and RITA

```bash
sudo jumpbox/jumpbox_configure.sh --apply --monitoring
```

This installs Zeek from the openSUSE `security:zeek` repository and runs it
standalone on the trunk interface, with the advertised lab routes as the local networks and
`zeekctl cron` every 5 minutes. Logs expire after 7 days. It also installs
RITA (`JUMPBOX_RITA_VERSION`, default v5.1.1; Docker and ClickHouse) with
its release installer, and imports the Zeek logs into a rolling database
every hour at minute 20.

**Disk:** the RITA containers take about 8 GB, and Zeek logs and ClickHouse
data grow with lab traffic. The script refuses when `/` is smaller than
`JUMPBOX_MONITORING_MIN_GB` (default 64). Give a monitoring jumpbox at least
64 GB (`JUMPBOX_DISK_SIZE=64G`, or `qm resize` and then re-run configure) and
watch `df -h /`. A full root stops dnsmasq from recording leases.

## Optional: student SSH accounts

Students reach their VMs over the VPN routes and need no jumpbox login. Some
courses do want accounts on the jumpbox itself. **Not on a jumpbox that
carries group or KOTH labs:** a student shell there reaches every protected
internal network without an entry host, so those labs require the staff-only
SSH filter above, which keeps student accounts from logging in at all. For
other courses:

```bash
sudo jumpbox/jumpbox_accounts.sh create students.csv
```

The CSV needs a header row with exactly one `SIS Login ID` column, as a Canvas
export has; other columns are ignored. Every login must be a valid account
name (`^[a-z_][a-z0-9_-]{0,31}$`). If any is not, the script names the line
numbers and creates nothing. Each account gets its own random password, which
must be changed at first login. The passwords are written only to a new
credentials file, never to the terminal or a command line:
`/root/jumpbox-credentials/jumpbox-credentials-<timestamp>-<random>.csv`,
mode 0600, in a directory with mode 0700 (the script creates it;
`JUMPBOX_CREDENTIALS_DIR` picks another). `JUMPBOX_CREDENTIALS_FILE` names the
file instead; it must not exist yet, and its directory must have mode 0700
too. That directory and every directory above it must be owned by root and
writable by no one else. Only one `create` runs at a time.

Each account is created locked (password and account expiry, which also
blocks SSH keys). Its password is first recorded in the run's pending journal
(`<credentials file>.pending`, mode 0600), then set while the account is still
locked; only then is the account unlocked and its row written to the
credentials file. An account that fails at any step stays locked and is
reported, and running `create` again gives it a new password. The journal is
deleted when every account succeeded; otherwise it is kept, and holds every
password the run set. Deliver each password privately.

When the course ends, lock the accounts that were never used:

```bash
sudo jumpbox/jumpbox_accounts.sh lock-stale                    # lists them
sudo jumpbox/jumpbox_accounts.sh lock-stale --apply [--keep alice,bob]
sudo jumpbox/jumpbox_accounts.sh unlock /root/locked-stale-accounts-<timestamp>.txt --apply
```

`lock-stale` selects login accounts (UID 1000–59999 with a real shell) that
`lastlog` reports as never logged in and that are not already locked. It locks
each one (`passwd -l`) and expires it (`chage -E 0`). Expiry also blocks SSH
key logins. The affected names go to a mode-0600 undo list in
`JUMPBOX_LOCK_LIST_DIR` (default `/root`), and `unlock` reverses exactly that
list.

## Script internals and test hooks

These names appear in the scripts but are not operator settings; do not put
them in `scripts/site.env`.

| Name | Where | What it is |
|------|-------|------------|
| `JUMPBOX_SYSROOT` | `jumpbox_configure.sh`, and the remote script `apply_headscale_policy.sh` sends | **Test hook.** A directory that prefixes every system path the script reads or writes (`/etc/...`), so the tests can run it against a scratch tree. Never set it on a real jumpbox. |
| `JUMPBOX_LISTENERS` | `scripts/headscale_policy.py` | A constant, not an environment variable: the processes allowed to listen on a non-loopback jumpbox address (`sshd`, `dnsmasq`, `tailscaled`, `systemd-resolve`, `systemd-network`, and systemd as pid 1 only on a TCP socket it shares with `sshd` and nothing else, as `ssh.socket` activation does). While any VLAN is protected, `apply_headscale_policy.sh` refuses if another process (a proxy, say) listens there. |
| `JUMPBOX_FACTS_PY` | `apply_headscale_policy.sh` | Python source the script pipes to the jumpbox over SSH (`sudo -n python3 -`) to read its listeners and SSH filter. |
| `JUMPBOX_INSTALLED_PY` | `apply_headscale_policy.sh` | Python source a dry run pipes to the jumpbox the same way, to read the installed protection file, lab egress table and unit, whether the unit is active, and the loaded egress table; the dry run reports nothing to do when they match the rendered ones. |
| `HEADSCALE_MEMFD_RUNNER`, `HEADSCALE_SUMMARY_PY` | `term_changeover.sh` | Python snippets the script runs: one hands the roster to the Headscale host through an in-memory file instead of a path, the other summarises the Headscale users and roster. |

Two settings that are real, if rarely changed: `HEADSCALE_DB` (where
`term_changeover.sh` finds the SQLite database inside `HEADSCALE_DIR`) and
`JUMPBOX_TS_KEY_DIR` (where `jumpbox_configure.sh --tailscale` places the
one-run auth-key file). Both are in `scripts/site.env.example`, with their
defaults.

## Troubleshooting

| Symptom | Check |
|---------|-------|
| Lab VMs get no address | `ip -br addr \| grep vlan` shows the `.1` gateways; `journalctl -u dnsmasq`; `df -h /`, because a full disk stops lease writes |
| Students cannot reach lab VMs | `tailscale status`; routes approved (`headscale nodes list-routes`); the policy grants the network; `sysctl net.ipv4.ip_forward` |
| A group or KOTH internal address does not answer from the VPN | intended: reach it through a host on the entry network. Staff or the portal host: add its tailnet address to `JUMPBOX_TAILNET_STAFF_IPS` and re-run `scripts/apply_headscale_policy.sh --apply` |
| A VLAN works but a new group's does not | the group's VLAN is outside `VLAN_BANDS` (an explicit tag; the startup log names it); widen the bands in both `.env` and `scripts/site.env`, then re-run configure |
| `netplan try` reverted | you did not confirm within the timeout, or the change cut your session; read the dry-run diff and re-run |
