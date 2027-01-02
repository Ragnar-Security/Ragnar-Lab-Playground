# Multi-machine labs on Proxmox

For Proxmox QEMU labs, the catalog can specify three independent things:
fixed addresses on the internal network (`address`), which machine serves DNS
for the lab (`dns`), and which machines must be up before others start
(`start_after` and `ready`). Without these keys, the NIC configuration, pool
addresses, jumpbox DNS and immediate starts are unchanged, even on an
activated site.

## Catalog example

Add a group like this under `deployment_groups` in `templates.yaml`. Replace
the example node, storage and template IDs with your own. The directory
server listens on the lab's internal network; the member is the entry point.

```yaml
deployment_groups:
  - display_name: Directory Lab
    backend: proxmox
    dns: server
    enabled: true
    group_mode: false
    uptime_minutes: 120
    extend_time_minutes: 60
    templates:
      - name: server
        type: qemu
        cores: 2
        memory: 4096
        template_locations: {node1: 7101}
        storage_locations: {node1: local-zfs}
        address: 10
        ready: {tcp: [53, 88, 389]}
      - name: member
        type: qemu
        cores: 2
        memory: 4096
        template_locations: {node1: 7102}
        storage_locations: {node1: local-zfs}
        entry_point: true
        internal_nic: true
        address: 20
        start_after: [server]
```

- `address` is the last octet of the machine's internal IPv4 address, not a
  complete address. The server and member above get `.10` and `.20` on the
  owner's internal network.
- `dns` is a group key. It names a machine in the same group that has an
  `address`. The jumpbox tells each machine in the lab, including the server
  itself, to use that server for DNS on its internal NIC.
- `start_after` is a machine key listing dependencies by their `name` in the
  same group. Put `ready` on each dependency, not on the machine waiting for
  it. A `ready` declaration on a machine nobody names is still validated,
  but the portal does not run the check.

## Readiness and startup

`ready` is a mapping. Set `agent: true`, `tcp: [ports]`, or both. `tcp` takes
1–8 distinct integer ports from 1 through 65535 and requires `address` on
that machine. `timeout_seconds` is an integer from 30 through 900; it defaults
to 600 seconds.

- **Guest agent:** enable the QEMU guest agent in the template and install
  and start it in the guest. On Proxmox VE 9, `VM.GuestAgent.Audit` on the
  portal's guests was verified for both `agent/ping` and
  `agent/network-get-interfaces`. If the machine has an `address`, the
  same check must see that IPv4 address on the NIC with its assigned lab MAC;
  getting a pool address instead is reported as `address`. An agent that is
  not running yet is retried; an unusable response (for example, permission
  denied) fails the check without waiting out the timeout. An agent-only
  ordered lab with no `address` or `dns` needs no network activation.
- **TCP:** all listed ports must accept a connection from the portal at the
  fixed address in the same polling round. Allow up to 3 seconds per connect,
  bounded by the time remaining. For the directory server, `53`, `88` and
  `389` test whether DNS, Kerberos and LDAP are listening, respectively.

Checks run every 5 seconds, bounded by the machine's timeout and the start
stage's deadline. **Readiness is liveness only.** It verifies neither guest
identity nor that DNS answers, authentication or other service operations
are correct. Keep any service-level checks or retries the workload needs.

Clones are made in parallel. With dependencies, every clone is configured
before any of them starts. Machines with no dependencies are in wave 0; each
other machine is one wave later than its latest dependency. Each start must
finish successfully in Proxmox and a fresh status read must say `running`,
including in the final wave. Once a wave has started, its named dependencies
are checked concurrently; all must pass before the next wave starts. The
sum of the largest configured check timeout in each wave may not exceed 900
seconds, even when individual checks are valid.

The **900-second start stage** begins after cloning and includes all starts
and checks. Each Proxmox start task wait is capped at **120 seconds** and by
the remaining stage time. A failed start, a failed or timed-out readiness
check, or lost deploy reservations fails the whole deployment. No live lab is
committed; the portal destroys every clone, including those never started.
A guest it cannot delete is tracked for cleanup and keeps its address claim.
A readiness failure names the machine and reason, for example `machine server
was not ready within 60 s (tcp 389)`. With no `start_after` dependencies,
machines start as they are created, even if they use fixed addresses or lab DNS.

## Fixed addresses and DHCP

`LAB_FIXED_HOSTS` is empty by default (off). Set the same inclusive `A-B`
range, for example `10-29`, in the portal's `.env` and on the jumpbox in
`scripts/site.env`. It must satisfy `2 <= A <= B <= 253` and end below
`JUMPBOX_DHCP_START` (`50` by default). `VLAN_BANDS` must also agree on both
sides. Fixed addresses and lab DNS are served only on `internal` and
`group-internal` bands.

The portal sets the MAC on the existing internal NIC: `net1` for a
machine with both an entry and an internal NIC, or `net0` when there is only
an internal NIC. It neither adds nor reorders NICs for these keys. No fixed
address is assigned on an entry NIC. A machine can use a pool address and
still use lab DNS; only the DNS server must have a fixed address.

The jumpbox renders `/etc/dnsmasq.d/jumpbox-lab-hosts.conf`, with one
`dhcp-host=<exact MAC aliases>,id:*,tag:vlan<T>,<fixed IPv4>,infinite`
reservation per fixed address. The aliases account for the VLAN, host number
and every possible DNS host number, including no lab DNS. `id:*` ignores the
DHCP client identifier. Once the old guest is destroyed, its reserved
address is reusable on the new guest's first request even if the old guest
never sent DHCPRELEASE or the new guest uses a different alias or identifier.

For lab DNS the jumpbox selects the DNS server using both the machine's MAC
and the receiving VLAN. A dual-homed lab DNS machine uses an entry MAC of
the form `0a:4c:00:V2:V1:V0`, where `V2:V1:V0` is its VMID as three hex
bytes, most significant first. It receives **no DNS server** on that NIC
(DHCP option 6 is omitted). Ordinary machines and labs without `dns` still
receive the jumpbox's DNS. The feature does not advertise a DNS search domain.

**One trust zone per VLAN.** DHCP is not authentication: machines on the
same VLAN are not isolated by a reservation or a DNS setting. Put workloads
that must be isolated on separate VLANs. The VLAN tag on every DHCP range,
fixed reservation and lab DNS option keeps it on its own network. A MAC from
another VLAN cannot select that VLAN's reservation or DNS address.

### Moving from a `static_mac` reservation

Retire old infinite leases in this order:

1. Destroy every lab that uses the old reservation and keep those catalog
   entries unavailable during the change.
2. In the catalog, replace `static_mac` on the affected machines with
   `address` set to the reserved host number.
3. Remove the old entry from `JUMPBOX_DHCP_RESERVATIONS` on the jumpbox.
4. Set `LAB_FIXED_HOSTS` in `scripts/site.env` and apply the jumpbox. The dry
   run lists the old leases on fixed addresses that would be retired.
   `--apply` retires them while dnsmasq is stopped, so they cannot strand a
   new reservation. Do not retire leases while old guests still use them.
5. Activate as below before making the updated catalog entries available.

## Upgrade and activation

1. Back up, stop the old portal and run `scripts/migrate_add_vm_lab_network.py`
   in a one-off container of the new image before it starts serving. Run
   this additive migration on upgrades **even if not using fixed addresses
   or ordered starts**. It adds `lab_address`, `start_wave`, `ready_check`
   and the `lab_network_activation` table. See the
   [production upgrade instructions](PRODUCTION_DEPLOYMENT.md#redeploy-an-existing-production-host).
2. On every site with a jumpbox, update its scripts. For fixed addresses
   or lab DNS, set `LAB_FIXED_HOSTS` in `scripts/site.env` and dry-run first.
   If the dry run lists any lease it would retire, or a
   `JUMPBOX_DHCP_RESERVATIONS` entry uses a host in the new fixed range on
   an internal band, follow [the lease migration order](#moving-from-a-static_mac-reservation):
   destroy the old labs before applying.
   Run `jumpbox_configure.sh --apply` to install the VLAN-scoped DHCP pools.
   If enabling fixed addresses, save the printed `lab network fingerprint: <sha256>`.
   The apply tests the full candidate dnsmasq configuration (main file,
   includes and conf-dir) before writing. If dnsmasq does not return under a
   new PID, it restores the previous files and leases. See
   [Lab jumpbox](JUMPBOX.md#fixed-lab-addresses) for the dry run and recovery.
3. Set the same `LAB_FIXED_HOSTS` in the portal's `.env`, or leave it empty
   if not using fixed addresses or lab DNS. On an enabled site, activate
   with the printed hash. `accept_lab_network.py` compares it to a render
   using the portal's own settings, checks the cluster and records the match
   only when run with `--apply`.
4. Start the portal. If using TCP readiness, complete the [TCP readiness
   network path](#tcp-readiness-network-path) before offering those labs.
   Make the new catalog entries available only when the applicable checks
   pass. Rehearse on [staging](STAGING.md#multi-machine-labs) first.

Activation needs a complete cluster view: `Sys.Audit` on `/` and `VM.Audit`
on `/vms`. Use a separate, one-off read-only token, for example with a
propagated `PVEAuditor` grant on `/`. Do not widen the portal token. With the
three audit variables exported in your shell, run the dry run, then repeat
with `--apply` and revoke the audit token after use:

```bash
docker compose run --rm -e PROXMOX_AUDIT_USER -e PROXMOX_AUDIT_TOKEN_ID \
  -e PROXMOX_AUDIT_TOKEN_SECRET vm-automation \
  python scripts/accept_lab_network.py '<sha256>'
```

Use the site's usual Compose files and replace `<sha256>` with the 64 hex
characters printed by the jumpbox. Activation refuses an incomplete audit
view, an unset or overlapping datacenter `mac_prefix`, or any current or
pending guest or template NIC in the `02:4c`, `06:4c` or `0a:4c` families.
There is no exception for an existing portal-managed NIC.

Changing `LAB_FIXED_HOSTS` or `VLAN_BANDS` requires another jumpbox apply and
portal activation in that order. For a layout change also follow
[the VLAN layout procedure](JUMPBOX.md#address-plan). Before reactivation,
drain and destroy labs with family MACs: stopping those guests leaves their
NICs configured. Recreate the portal with its updated `.env`. The portal
compares its render to the recorded fingerprint; it does **not** inspect the
running jumpbox on deploy. Never change the jumpbox alone. Make at least one
fixed-address machine a dependency with `ready`. Only machines named in
`start_after` are checked. An unordered lab has no checks, and an ordered
lab's final wave has none; those machines can come up on pool addresses
without a readiness check of their own if the jumpbox is stale.

Turning `LAB_FIXED_HOSTS` off removes the jumpbox's lab hosts file but not
the leases it handed out. Those leases never expire, and dnsmasq does not give
a leased address to another MAC, for example a `JUMPBOX_DHCP_RESERVATIONS`
entry for the same host number. After you destroy the labs, free the addresses
on the jumpbox:

```bash
sudo systemctl stop dnsmasq
sudo sed -i -E '/^[0-9]+ (02|06|0a):4c:/d' /var/lib/misc/dnsmasq.leases
sudo systemctl start dnsmasq
```

### TCP readiness network path

On a Headscale site, give the portal's tailnet node a route to the internal
lab VLANs. Keep all isolation and management-egress rules in place:

1. Add the portal's exact tailnet IP to `JUMPBOX_TAILNET_STAFF_IPS` in
   `scripts/site.env`, not a subnet or a roster device address.
2. With the portal running, run `scripts/apply_headscale_policy.sh --apply`
   with the site's settings. It verifies that the staff IP belongs to a live,
   non-roster node, installs the jumpbox protection file and lab egress table,
   then applies the Headscale policy.
3. Verify that a dry run reports the loaded policy matches the render, or
   that `scripts/headscale_policy.py diff` on the current and desired
   policies prints nothing.
4. From **inside the portal container**, connect to a known listening port
   at a test guest's **internal** address. A successful connection from the
   Docker host alone does not prove the container has the route. For example,
   using your site's Compose files and substituting the guest address and port:

   ```bash
   docker compose exec -T vm-automation python -c \
     'import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 3).close()' \
     '<guest-internal-ip>' '<listening-port>'
   ```

The staff-IP exception admits forwarded traffic in both directions at the
jumpbox. Independently ensure that the Headscale policy grants no lab subnet
access to any port on the portal's tailnet address. Verify from a lab guest
on staging that no portal TCP port is reachable while the portal-to-lab
connection succeeds. Do not put TCP-readiness labs into service if either
check fails.

## Refusals

| Situation | What the portal reports |
|---|---|
| An LXC machine (including a machine with no `type`) uses a machine key or receives group `dns` | `is not supported on LXC machines` |
| A King of the Hill (KOTH) group or game uses any of these keys | `address, dns, start_after and ready cannot be used in a koth game` |
| The group resolves to AWS or Google Cloud instead of Proxmox | `lab networks (address, dns, start_after, ready) need the proxmox backend, not <backend>` |
| Fixed address or lab DNS requested outside the served bands (including an explicit group VLAN outside them) | `internal VLAN <tag> is not in the internal or group-internal band, where the jumpbox serves fixed addresses and lab DNS` |
| No activation or the recorded fingerprint differs from the portal's render | `Lab networks are not activated on this site (run scripts/accept_lab_network.py after applying the jumpbox)` |

With `LAB_FIXED_HOSTS` unset, the catalog rejects `address` or `dns` with a
message naming that setting. It also refuses out-of-range or duplicate host
numbers, a non-integer `address`, unknown DNS machine names or a DNS server
without `address`. If a machine has `entry_point: true` and
`internal_nic: false`, the whole group is refused when it uses `dns` or when
that machine declares `address`. As in every lab, machine names must be distinct, and
`start_after` must not name an unknown machine, the same machine twice, or
itself, and cannot contain a cycle. Each named machine needs a valid `ready`
check. Even when no machine waits on a `ready` declaration, it is subject
to the LXC, KOTH, cloud and distinct-name rules and `ready.tcp` still needs
`address`.

A catalog `static_mac` cannot share `net0` with a generated lab MAC: do not
use it for any machine in a `dns` lab or on an addressed machine without an
entry NIC. With `LAB_FIXED_HOSTS` set, neither `static_mac` nor
`JUMPBOX_DHCP_RESERVATIONS` may use a reserved MAC family. The jumpbox also
refuses legacy reservations for host numbers in the fixed range on the
internal bands. When a generated MAC encodes the VMID, that VMID must fit
in 24 bits.

Deployments that claim fixed addresses on one internal VLAN are serialized.
A concurrent claimant gets HTTP 409 (`Another deploy on this lab network is
in progress; try again when it finishes`). An address held by a live machine
also returns 409 (`Another lab on this network already uses <address>;
destroy it first`). An address held for cleanup returns `A machine from an
earlier failed deploy is still being cleaned up; try again in a few minutes`.
If a survivor line that the portal cannot read names the address, the answer is
`A machine from an earlier failed deploy may still use <address>; an
administrator must check it first`. If not even the address can be read from
the line, every lab with fixed addresses is refused: `A failed deploy left a
machine whose record cannot be read, so it may use any fixed address and no lab
with fixed addresses can start. An administrator must check the lines in the
.corrupt file beside the failed-deploy survivor file and delete those of
machines that are gone`. Labs without fixed addresses are not affected. See
"Failed-deploy survivors" in `docs/PRODUCTION_DEPLOYMENT.md`.
If the survivor files cannot be read, the portal refuses rather than risk
reusing an address. These refusals occur before any new reservation or clone.

## Images that configure addresses themselves

An in-guest static address takes precedence over DHCP. For an existing
image that pins an address in the guest, declare its actual octet in the
catalog and point `dns` at the directory server. If the octets disagree, the
DHCP reservation is unused and a TCP check at the catalog address (or an
agent check comparing the address on the lab NIC) can fail the deploy.
Alternatively, leave off `address` and `dns` and use `start_after` with
`ready: {agent: true}` on the dependency to check only liveness. The image
then remains responsible for its own addressing and DNS.

New DHCP-configured images can leave internal addresses and DNS to the
jumpbox rather than setting them at boot. Still prepare the directory
server and member machines as appropriate, including removing stale build
records and keeping any domain-level verification or retries they need.

## Rollback

Before switching to a release that predates multi-machine labs:

1. **Disable.** While still on the new image, remove groups using these keys
   from the catalog. `enabled: false` alone is not sufficient; an older
   release can still receive a direct launch request. Block new launch
   requests at the ingress, including admin launches, while letting
   in-flight requests finish.
2. **Drain and fence.** In the portal database, wait for both counts below
   to be zero and for in-flight deployments to finish. Wait as well until the
   portal has imported both pending survivor files, which it does every minute:
   neither `data/untracked-survivors.jsonl` nor
   `data/untracked-survivors.jsonl.importing` may exist. The older release would
   import them without their fixed addresses, and a later upgrade could then
   give such an address to a second machine. Then stop the portal container
   (`docker compose stop vm-automation`) and check both files once more.

   ```sql
   SELECT COUNT(*) FROM vmid_reservations;
   SELECT COUNT(*) FROM node_memory_reservations;
   ```

3. **Switch.** Record the counts and check the pending files in step 4
   before starting the previous image at its recorded digest.
4. **Keep.** Keep the database and `data/`, including the additive schema
   and the activation row. Do not restore the database just to undo this
   migration. Leave the jumpbox on the new scripts; an older
   `jumpbox_configure.sh --apply` reinstates untagged DHCP ranges. Keep
   the lab-hosts file while any live record or pending survivor still
   needs it. Running guests keep their NIC MACs, fixed addresses and DNS
   as long as the jumpbox serves them.

   ```sql
   SELECT COUNT(*) FROM vm_records
   WHERE destroyed = 0 AND (lab_address IS NOT NULL OR start_wave IS NOT NULL);
   ```

   Also inspect the two pending survivor files (`data/untracked-survivors.jsonl`
   and `data/untracked-survivors.jsonl.importing`). If either exists, use
   `grep -c '"lab_address"' <file>` to count fixed-address survivors.
   A nonzero count in the database or either file means keep the file;
   an unreadable file is not a zero count.
