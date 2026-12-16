# Rolling out per-student internal VLANs

This runbook upgrades a running site to the release that gives every student
an internal VLAN of their own, 2.0.0 (`CHANGELOG.md`, the 2.0.0 section's
upgrade notes). Run it once, at
a term changeover, in this order. It uses `docs/JUMPBOX.md`,
`docs/TERM_CHANGEOVER.md` and `docs/STAGING.md`; every `<...>` value is a
placeholder for your site's own.

The examples assume the default `VLAN_BANDS`
(`entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4`).
With another layout, read each tag and address from your own bands
(`docs/JUMPBOX.md`, "Address plan"): student *i* has entry VLAN
`entry.first + i` and internal VLAN `internal.first + i`.

## Rules for the whole rollout

### Run the access check after every change

Run a student-access check after every section below. No script in this
repository performs it; it is site-provided. Write it against your own
Headscale and roster. It reads the Headscale nodes of the roster logins (users
without nodes, staff and `zz-*` logins are skipped), probes each student's
**entry** /24 and a foreign student's, and prints
`student nodes: N; reach own /24: K; LOST own /24: L; also reach a foreign /24: F; filter entries on jumpbox: E`.
It must exit 1 when `L > 0` **or `F > 0`**: a student losing their own
network and a student reaching another student's network are both failures.

What it proves is limited on purpose: the roster-wide check covers only the
entry /24s. The internal VLANs are proved elsewhere, on one or two students:
by the staging acceptance test (`docs/STAGING.md`, section 7, steps 5-8: each
student reaches their own three addresses and none of the other's, on the
entry and the internal networks) and by the production smoke test (section 6,
pass criteria 6h). Neither of those replaces the roster-wide check, and the
roster-wide check does not repeat them.

The expected results (`F = 0` is part of every one of them):

- **Baseline (section 1):** exit 0, `L = 0` and `F = 0`. Record `N` and `K`.
  A red baseline stops the rollout before anything changes.
- **After sections 2 and 3:** exit 0, `F = 0`, and `N`, `K`, `L` exactly
  equal the baseline.
- **After section 5** (new roster, so `N` changes): exit 0, `L = 0` and
  `F = 0`. Record `N` and `K` as the post-changeover baseline.
- **After each policy apply in section 6 and after section 7:** exit 0 with
  `F = 0` and the post-changeover counts.

**At the first result that differs, or the first `F > 0`, stop.** Then decide
between a forward fix and a rollback as section 8, "Decide first", says,
before undoing anything.

### Procedure R: restore Headscale as one set

Only rollback uses this (section 8, item 3). It puts back, **with Headscale
stopped**, the database, key ID index and key CSV that stage 1 replaced,
together with the policy file that stage 4 replaced. Headscale checks that
every user the policy names exists, so the outgoing database must never
start under the incoming policy, or the reverse. Run it on the Headscale
host, in `HEADSCALE_DIR`, after setting `HEADSCALE_HOST` in that shell to
exactly the value the apply script used and pasting `undo_file` from
`docs/TERM_CHANGEOVER.md` "Undo one file".

- Every replaced file was printed as `backup: <path>` (a copy exists; it is
  copied back over the live file, which must exist, keeping its owner and
  mode) or `absent-before: <path>` (there was no file; the one the stage
  created is deleted). Remote paths carry the `<HEADSCALE_HOST>:` prefix.
  `undo_file` requires exactly that prefix (IPv6-safe) and refuses, changing
  nothing, a line from another host or without one, a mode other than
  `check`/`apply`, and a `backup:` line whose backup or live file is missing.
- `DB_LINE`, `INDEX_LINE` and `KEYS_LINE` are the database, key ID index,
  and key CSV lines from the same stage 1 backup. Never restore the
  database alone: key IDs can be reused. `POLICY_LINE` is stage
  4's `backup:` line. Leave a line empty if its stage printed none:
  `undo_file` leaves that file alone.

```bash
DB_LINE='<stage 1 database line, or empty>'; INDEX_LINE='<stage 1 key ID index line, or empty>'
KEYS_LINE='<stage 1 key CSV line, or empty>'; POLICY_LINE='<stage 4 line, or empty>'
HOST_FILE='<host policy file>'
undo_file check "$DB_LINE" "$PWD/headscale/data/db.sqlite" "$HEADSCALE_HOST" \
  && undo_file check "$INDEX_LINE" "$PWD/students_with_keys.ids" "$HEADSCALE_HOST" \
  && undo_file check "$KEYS_LINE" "$PWD/students_with_keys.csv" "$HEADSCALE_HOST" \
  && undo_file check "$POLICY_LINE" "$HOST_FILE" "$HEADSCALE_HOST" && test -f "$HOST_FILE" && echo lines-ok
[[ -n "$POLICY_LINE" ]] || sha256sum "$HOST_FILE"   # no stage-4 backup: must equal section 1's record
```

Expected: `lines-ok`, and without a stage-4 backup a hash equal to section
1's record. Otherwise stop: nothing has been modified. Then:

```bash
docker compose stop headscale \
  && undo_file apply "$DB_LINE" "$PWD/headscale/data/db.sqlite" "$HEADSCALE_HOST" \
  && undo_file apply "$INDEX_LINE" "$PWD/students_with_keys.ids" "$HEADSCALE_HOST" \
  && undo_file apply "$KEYS_LINE" "$PWD/students_with_keys.csv" "$HEADSCALE_HOST" \
  && undo_file apply "$POLICY_LINE" "$HOST_FILE" "$HEADSCALE_HOST" \
  && docker compose start headscale
for i in $(seq 1 30); do docker compose exec -T headscale headscale policy get > /dev/null 2>&1 && break; sleep 1; done
docker compose exec -T headscale headscale policy check --file '<HEADSCALE_POLICY_FILE>'   # must exit 0
docker compose exec -T headscale headscale users list                                      # the outgoing roster, staff, infrastructure
[[ -z "$POLICY_LINE" ]] || { docker compose exec -T headscale headscale policy get > /tmp/policy.readback \
  && python3 -c 'import json,sys; a,b=(json.load(open(p)) for p in sys.argv[1:]); sys.exit(a != b)' /tmp/policy.readback "$HOST_FILE" \
  && echo restored; }
```

Expected: Headscale starts, `policy check` exits 0, the user list is the
outgoing roster plus the staff and infrastructure users, and (with a stage-4
backup) `restored`. If Headscale does not start, `docker compose logs
headscale` names the user the policy lacks: the set is mixed, so stop and
escalate. A matching file proves only what Headscale serves, not what it has
loaded (`docs/CLOUD_BACKENDS.md`, "Apply the Headscale policy"). The peer
check comes after the roster and portal restore (section 8, item 3); the
access check that follows is the proof of what is enforced.

## 1. Preconditions and pre-change records

All of these must hold before continuing:

- The maintenance window is approved, and the staging acceptance test
  (`docs/STAGING.md`, section 7) has a recorded pass at the release you are
  deploying.
- The term is over. The admin dashboard shows no live VM record, and the
  cluster holds no production portal guest. On a Proxmox node (VMIDs and
  guests are read cluster-wide from `/cluster/resources`, never from one
  node's `qm list`):

  ```bash
  pvesh get /cluster/resources --type vm --output-format json | python3 -c '
  import json, re, sys
  for r in json.load(sys.stdin):
      name = r.get("name") or ""
      if re.match(r"(student|group)-", name) and not name.startswith("student-zz-"): print(r["vmid"], name)'
  ```

  It prints nothing. Staging's own `student-zz-*` guests are excluded;
  destroy them anyway before the changeover.
- **`JUMPBOX_SSH` is set** in production's `scripts/site.env`
  (`ubuntu@<jumpbox-mgmt-address>` or equivalent), and from the operator
  machine `ssh -o BatchMode=yes <JUMPBOX_SSH> tailscale status --json` prints
  JSON with `"BackendState": "Running"`. `term_changeover.sh --apply` runs
  the policy preflight (`apply_headscale_policy.sh --preflight`) before its
  first stage and refuses without this. Do not run that preflight yet: it
  renders the policy from the portal's export, and the pre-upgrade portal
  exports no `config.vlan_bands`, so it cannot pass until section 2 has
  upgraded the portal. Section 2 ends with it.
- **A free pair for the smoke test.** Section 6 imports one test login, and
  `scripts/import_students.py` gives it the pair after the current highest
  roster pair. So the new roster must leave one pair free. From the repository
  root, read the cap from the production `scripts/site.env` (the tool never
  falls back to the shell's environment; name the file explicitly):

  ```bash
  python3 -c 'import sys; sys.path.insert(0, "."); from scripts.build_students_merged import bands_from_site_env, read_canvas, roster_max; b = bands_from_site_env(sys.argv[2]); n = len(read_canvas(sys.argv[1], b)); print(n, roster_max(b)); sys.exit(n >= roster_max(b))' <canvas-export>.csv scripts/site.env
  ```

  It prints the roster size `n` and the pool size, and exits 0.
  - **The reservation:** pair `entry.first+n / internal.first+n`
    (`100+n / 200+n` by default) belongs to the smoke test from section 6b
    until its cleanup (6i). **No late roster import may run while the smoke
    test holds that pair**; `import_students.py` and the admin roster tools
    wait until 6i's item 8 verification has passed. After cleanup the
    released pair is free again, and the next import takes it.
  - If the roster fills the `entry` band, no pair is free. Stop and choose:
    skip section 6 (the staging pass then stands alone), or run it before
    seeding the full roster.
- **VLAN pair audit, against the layout this upgrade sets.** The pre-upgrade
  portal exports no `VLAN_BANDS` (it has only `JUMPBOX_VLAN_BANDS`, which
  lacks the `internal` band), so the audit takes the new layout as
  `--bands`. First decide the `VLAN_BANDS` value section 2, step 2 will set:
  the new default, or your converted layout. Put it in the shell, then run
  the audit from the new release's checkout:

  ```bash
  NEW_VLAN_BANDS='entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4'
  docker exec <PORTAL_APP_CONTAINER> python scripts/export_network_slots.py > slots.json \
    && python3 scripts/audit_vlan_pairs.py --bands "$NEW_VLAN_BANDS" slots.json
  ```

  (That value is the default; replace it with your converted layout if you
  set one.) It must print `ok`. Without `--bands` it refuses the pre-upgrade
  export with exit 2. On any problem, stop before any rollout change. Fix
  the offending rows: remove them, or renumber them to free pairs, with the
  audit's output naming each one. Then run the audit again; it must print
  `ok`. If the rows cannot be corrected, stop and escalate. There is no
  purge-first path: `term_changeover.sh` cannot stop before its policy
  stage. Keep `NEW_VLAN_BANDS` for section 2, step 2.
- **Lab subnets clear of the management side.** On the jumpbox, with
  `jumpbox_netgen.py` copied to `jumpbox/`:

  ```bash
  ip -4 -j route show table all | python3 -c '
  import ipaddress, json, sys; sys.path.insert(0, "jumpbox"); import jumpbox_netgen as ng
  bands = ng.parse_bands(sys.argv[1])
  lab = [ipaddress.ip_network(ng.gateway(t, bands), strict=False) for t in ng.vlan_tags(bands)]
  bad = sorted({(r["dst"], r.get("dev", "")) for r in json.load(sys.stdin)
                if r["dst"] != "default" and not r.get("dev", "").startswith(("vlan", "tailscale"))
                and any(ipaddress.ip_network(r["dst"], strict=False).overlaps(n) for n in lab)})
  print(bad or "no-overlap"); sys.exit(1 if bad else 0)' '<VLAN_BANDS value>'
  ```

  Expected: `no-overlap`. Any route on the management NIC, `docker0` or
  another non-lab device that overlaps a generated lab subnet stops the
  rollout.
- **Jumpbox records, made before the backup so they are inside it:**
  - If the jumpbox carries a hand-loaded, log-only VLAN-to-VLAN table (called
    J1 below: `inet jumpbox_vlan_isolation` with log rules, prefix
    `jb-xvlan`), `sudo sh -c 'nft list table inet jumpbox_vlan_isolation >
    /root/j1-before-j2.nft'`. Otherwise record "no J1".
  - `ip -br addr | grep -c '^vlan' | sudo tee /root/vlan-count-before`.
  - Then take a Proxmox backup of the jumpbox VM.
- **Policy record:** on the Headscale host, `sha256sum <host policy file>`,
  kept with your change record. Procedure R compares against it when stage 4
  installed nothing.
- Run the access check and record the result as the baseline.

## 2. Deploy the portal

Every command below runs from the **new** image in a one-off container
(`docker compose -f <PORTAL_COMPOSE> run --rm`), with the old portal stopped.
Never `exec` them in the running portal: the old image lacks the new
scripts, and a new script copied into it imports modules the old release
does not have. Every step stops the rollout when it fails.

1. **Record the pre-upgrade layout.** Before editing anything, note the
   layout the stored student pairs were numbered under: the value of
   `JUMPBOX_VLAN_BANDS` in the pre-upgrade `.env`, or, where it was unset,
   the pre-upgrade default
   `entry:100-200:0:0 group-entry:300-399:200:2 group-internal:400-500:300:4`.
   It seeds the layout record in step 5.
2. **Set the new layout.** The old value cannot be kept under the new name:
   `VLAN_BANDS` requires an `internal` band, which no `JUMPBOX_VLAN_BANDS`
   value had, and the portal refuses to start without it. In `.env`, delete
   `JUMPBOX_VLAN_BANDS` and any `GROUP_ENTRY_VLAN_*` /
   `GROUP_INTERNAL_VLAN_*` line, then either leave `VLAN_BANDS` out to take
   the default, or set it to a converted layout that adds an `internal` band
   the size of `entry`, overlapping no other band (`docs/JUMPBOX.md`,
   "Address plan"). Either way it is the `NEW_VLAN_BANDS` value the pair
   audit in section 1 passed; a different value needs that audit again.
   Make exactly the same change in `scripts/site.env`.
   Leave `LAB_BRIDGE` and `VMID_RANGE` absent.
3. **Build or pull the new image, then stop the old portal.** The release's
   image is built from the checkout (`docker compose -f <PORTAL_COMPOSE>
   build vm-automation`) or, on a host running a released image, pulled
   (`docker compose -f <PORTAL_COMPOSE> pull vm-automation`). End any KOTH
   game (`/admin/koth`) while the old portal still runs: the KOTH index
   repair in step 4 refuses, with exit 2, while one is active. Then
   `docker compose -f <PORTAL_COMPOSE> stop vm-automation`.
4. **Run every schema migration.** They come before the layout steps
   because `accept_vlan_layout.py` reads `vm_records` through the new code's
   model, which selects `vm_records.staff_managed`, and fails until
   `migrate_add_staff_managed.py` has added it.

   ```bash
   (
     set -e
     for migration in migrate_koth_claim_mode.py migrate_add_session_version.py \
                      migrate_vm_deletion_retry.py migrate_add_password_reset_tokens.py \
                      migrate_add_coordination_tables.py migrate_add_alert_outbox.py \
                      migrate_add_vm_backend.py migrate_add_protected_vlans.py \
                      migrate_koth_flag_submission_index.py migrate_add_staff_managed.py; do
       docker compose -f <PORTAL_COMPOSE> run --rm -T vm-automation python scripts/$migration
     done
     echo "migrations: ok"
   )
   ```

   Go on only after `migrations: ok`. These are the same migrations as
   `docs/PRODUCTION_DEPLOYMENT.md` step 3; each skips what is already
   present.
5. **Seed the layout record, then dry-run the accept.** The layout
   migration needs the pre-upgrade layout from step 1. It refuses without
   it while student pairs are stored, and refuses a layout that does not
   route every stored pair. The portal refuses to start while pairs are
   stored and no layout is recorded, so this step cannot be skipped:

   ```bash
   docker compose -f <PORTAL_COMPOSE> run --rm -T vm-automation \
     python scripts/migrate_add_vlan_layout_record.py --bands '<pre-upgrade layout from step 1>' \
     && docker compose -f <PORTAL_COMPOSE> run --rm -T vm-automation python scripts/accept_vlan_layout.py
   ```

   The dry run lists every student network that moves, and exits non-zero
   on a blocker (a live VM record, or a stored pair outside the new bands).
   With the default layouts on both sides it lists internal networks only:
   internal VLAN 200 moves from `10.200.0.0/24` to `10.100.1.0/24`, and
   201-299 move from `outside every band` to their first network. **Any
   entry network in the list means the new `VLAN_BANDS` is wrong: stop and
   fix it.**
6. **Accept the change.** The new layout differs from the recorded one, so
   the portal refuses to start until it is accepted. No VM is live
   (section 1):

   ```bash
   docker compose -f <PORTAL_COMPOSE> run --rm -T vm-automation python scripts/accept_vlan_layout.py --apply
   ```

7. Start the new portal: `docker compose -f <PORTAL_COMPOSE> up -d`.

Verify: `docker exec <PORTAL_APP_CONTAINER> python
scripts/export_network_slots.py | jq -r .config.vlan_bands` prints the band
string, and the portal started. Later starts refuse while a stored student
pair lies outside the bands, or while `VLAN_BANDS` differs from the recorded
layout and any student pair is stored (`docs/JUMPBOX.md`, "Address plan").
Then run the access check.

Now that the portal exports its `VLAN_BANDS`, run the policy preflight with
this release's scripts: `scripts/apply_headscale_policy.sh --preflight` must
end with `preflight passed` (with the proxmox backend, after `ready: the
jumpbox (<JUMPBOX_SSH>) answers and its Tailscale is Running.`). It changes
nothing. If it fails, fix what it names before section 3: the changeover
(section 5) runs the same preflight and refuses without it.

## 3. Adopt the jumpbox

**Before the first adoption command, remove `JUMPBOX_TS_ROUTES`** wherever
`jumpbox_configure.sh` can read it. The script refuses to run in any mode,
the dry run included, while it is set, so a stale copy blocks the adoption
even when the checkout's file is clean. The setting is no longer read,
because the script advertises one `/24` per VLAN in `VLAN_BANDS` instead of a
covering route. Remove it from:

- the `site.env` file the script actually reads: `jumpbox/site.env` on the
  jumpbox when you copy the scripts there (`docs/JUMPBOX.md`, section 2), or
  the file named by `SITE_ENV_FILE`, as well as the checkout's `scripts/site.env`;
- the environment you invoke it from: `unset JUMPBOX_TS_ROUTES` in the shell,
  and check `sudo env | grep JUMPBOX_TS_ROUTES` prints nothing.

Removing it changes nothing on the running jumpbox: plain `--apply` never
changes the advertised routes, and section 9 replaces them.

Follow `docs/JUMPBOX.md` "Adopting a jumpbox that was built by hand" from an
interactive console session, with `scripts/site.env` carrying the same
`VLAN_BANDS`. Never start `nftables.service`. Read the differences you
recorded when you adopted the staging jumpbox first.

Check that the jumpbox is a tagged node. On the jumpbox,
`sudo tailscale status --json | python3 -c 'import json, sys;
print(json.load(sys.stdin)["Self"].get("Tags"))'` must print
`['tag:jumpbox']`; `None` means it joined untagged, and Headscale then treats
it as a node of its user (`docs/JUMPBOX.md`, step 3). The script cannot fix
that, and nothing in this section needs it fixed yet. Fix it in section 9
step 2, in place and without taking the jumpbox off the tailnet, as
`docs/JUMPBOX.md` "Tagging a jumpbox that joined untagged" describes.

The dry run lists the dnsmasq open-file drop-in
(`/etc/systemd/system/dnsmasq.service.d/60-jumpbox-limits.conf`): without it
dnsmasq does not start with 401 VLANs. It does not list the `apt-get
install` it runs if dnsmasq or the guest agent is missing. It also lists the
lab egress table (`/etc/nftables.d/jumpbox-lab-egress.nft` and
`jumpbox-lab-egress.service`), which every `--apply` installs. That table
removes any egress a hand-built jumpbox gave lab VMs toward the management
network or the internet. No lab may need outbound internet during a session;
package installs belong in the image build. The table needs `nft`, and the
script needs `/etc/jumpbox/tailnet-protection.json`: before the first
`--apply`, write `{"vlans": [], "staff_ips": []}` there, which protects
nothing until section 9 installs the real set. Its unit switches IP
forwarding on only after the table has loaded; remove any other file in
`/etc/sysctl.conf` or `/etc/sysctl.d/` that sets `ip_forward` or
`forwarding`, so nothing switches it on behind the unit. Plain `--apply`
never changes the advertised routes; section 9 replaces them.

- Before moving the hand-built files aside, compare them with the rendered
  netplan (`python3 jumpbox/jumpbox_netgen.py netplan --bands "<VLAN_BANDS
  value>" --mgmt-if <mgmt> --trunk-if <trunk>`). With the default bands, the
  only VLAN differences must be `vlan200` moving from `10.200.0.1/24` to
  `10.100.1.1/24`, the new `vlan201`-`vlan299`, and `vlan500`.
- After `--apply`:
  - `ip -br addr show vlan200` lists only `10.100.1.1/24`. If
    `10.200.0.1/24` is still there, run `sudo ip addr del 10.200.0.1/24 dev
    vlan200`, then `ip -br addr show vlan200` again; it must list only
    `10.100.1.1/24`.
  - `ip -br addr show vlan299` lists `10.199.1.1/24`.
  - `ip -br addr | grep -c '^vlan'` and `grep -c '^dhcp-range='
    /etc/dnsmasq.d/jumpbox.conf` both print the number of tags in
    `VLAN_BANDS` (`401` by default).
  - `systemctl show dnsmasq -p LimitNOFILESoft` prints
    `LimitNOFILESoft=65536`.
  - dnsmasq and the Tailscale daemon are active. The unit name depends on how
    Tailscale was installed: `tailscaled` (apt) or
    `snap.tailscale.tailscaled` (the snap that `jumpbox_configure.sh
    --tailscale` installs). `systemctl is-active dnsmasq; systemctl is-active
    tailscaled || systemctl is-active snap.tailscale.tailscaled` prints
    `active` twice, the second from whichever unit exists.
  - `sudo nft list table inet jumpbox_lab_egress` shows chain `forward`
    (`type filter hook forward priority -10; policy accept;`) holding exactly
    two rules, `iifname "vlan*" oifname "vlan*" return` and `iifname "vlan*"
    oifname != "tailscale0" counter drop`, and no set (`docs/JUMPBOX.md`,
    "Lab egress"). The protection file this section wrote is empty, so the
    tailnet drops for protected VLANs and their staff exemptions arrive only
    with section 9, step 3. `systemctl is-enabled jumpbox-lab-egress.service`
    prints `enabled`.
- **Staff-only SSH (required).** `sudo jumpbox/jumpbox_configure.sh --apply
  --ssh-staff-only` (`docs/JUMPBOX.md`, "Staff-only SSH"), with
  `JUMPBOX_SSH_STAFF_IPS` listing the staff devices. A lab VM can otherwise
  reach the jumpbox's own SSH: that traffic is input to the jumpbox, not
  forwarding, so neither the egress table nor J2 covers it. Verify:
  - `sudo nft list table inet jumpbox_ssh` shows the final `counter drop`
    rule, and `systemctl is-enabled jumpbox-ssh-filter.service` prints
    `enabled`;
  - a staff login from a listed device works, and so does the operator
    machine's `ssh <JUMPBOX_SSH> true` over the management NIC; test both
    before closing the console;
  - no lab VM exists at this point, so section 6h proves that a lab VM
    cannot SSH to the jumpbox.
- Run the access check.

## 4. Audit the live `templates.yaml`

Every enabled individual group with a single machine sets
`internal_nic: false` on its entry point.

## 5. Run the changeover

Upgrade Headscale to 0.29.8 or a later 0.29.x before running
`scripts/term_changeover.sh --apply <canvas-export>.csv`. Before stage 1
it runs the policy preflight. On a Proxmox site it must print `ready: the
jumpbox (<JUMPBOX_SSH>) answers and its Tailscale is Running.`; a failed
preflight stops with `nothing was changed`. Then its four stages run
(`docs/TERM_CHANGEOVER.md`), and stage 4 applies the policy for the new
roster. Stage 3 purges the outgoing term from the portal database
(`scripts/purge_roster.sql`): every student, every student group and its
membership, and every KOTH game with its teams, boxes and flags. The
group and KOTH protection of section 9 therefore comes after this section,
once the new term's groups and games exist. **Record every `backup:` and
`absent-before:` line the run prints, verbatim**, for a rollback:

- stage 1: the Headscale database (`backup:`) and key file (`backup:`, or
  `absent-before:` when there was none) — Procedure R's `DB_LINE` and
  `KEYS_LINE`;
- stage 2: the local and production roster CSVs (each `backup:` or
  `absent-before:`);
- stage 3: the MySQL dump (`backup:`, a `pre-term-changeover-*.sql`);
- stage 4: the policy `backup:` line (Procedure R's `POLICY_LINE`). If it
  scrolled away, use the newest `<policy file>.<YYYYmmddTHHMMSSZ>` on the
  Headscale host, as `backup: <HEADSCALE_HOST>:<that path>`.

Verify:

- Stage 4 printed `verified: the jumpbox lists every roster device as a
  peer.` That line is required: without it the stage failed, and no student
  may be told the VPN is open. If the stage restarted Headscale once and then
  verified, that is a pass; record it.
- The dry run of `scripts/term_changeover.sh <canvas-export>.csv` reports
  every stage, including stage 4, `nothing to do`.
- The section 1 audit, re-run, prints `ok`.
- The access check exits 0 with `LOST own /24: 0`.
- **Install the Headscale peer watchdog** on the operator host
  (`docs/JUMPBOX.md`, "Headscale peer watchdog"): the service and timer
  units, then `systemctl enable --now headscale-peer-watchdog.timer`. Its
  first run logs `ok: the jumpbox lists every roster device as a peer.`
  (`journalctl -u headscale-peer-watchdog.service`). Headscale 0.27.1 can
  leave the jumpbox without peers after the jumpbox's Tailscale reconnects;
  the watchdog restarts Headscale once when that happens. After a jumpbox
  reboot or Tailscale restart, `scripts/apply_headscale_policy.sh --apply`
  runs the same check at once.

## 6. Production smoke test with one `zz-` user

Run this after section 5, before students are told the VPN is open. It uses
the normal policy apply; nothing is swapped.

**a. A two-machine group.** Use an enabled individual group with an entry
point and a plain machine, if production has one. Otherwise add a temporary
enabled group `zz-internal-vlan-smoke`, shaped like
`templates.example.yaml`'s `two-machine-individual-example`, with a small
Linux template (with the QEMU guest agent) present on the production nodes.
Then run `cd <PORTAL_DIR> && docker compose -f <PORTAL_COMPOSE> restart
vm-automation` and wait until the container reports `healthy`.

**b. A unique login and its slot.** Every run uses a fresh login, so a rerun
never meets a leftover.

1. Set `S=zz-smoke-$(date -u +%m%d%H%M%S)-$RANDOM` and record it. Then check
   that it is absent everywhere before using it. All of these must hold, and
   any hit means pick a new `S`:
   - `SELECT COUNT(*) FROM users WHERE login_id='$S'` and `SELECT COUNT(*)
     FROM student_whitelist WHERE login_id='$S'` are both `0`;
   - `headscale users list -o json | jq --arg s "$S" '[.[] | select(.name ==
     $s)] | length'` prints `0`.
2. The free pair still exists: `docker exec <PORTAL_APP_CONTAINER> python
   scripts/export_network_slots.py | jq '[.users[].entry_vlan] | max'` prints
   less than the last tag of the `entry` band (at most `198` by default).

**c. The Headscale user, first.** On production Headscale, `headscale users
create "$S"`. Creating it before the policy names it means `headscale policy
check` never sees an identity that does not exist yet.

**d. The roster row.**

1. Write `<PORTAL_DIR>/data/$S.csv` containing `SIS User ID,SIS Login ID` /
   `0,$S`.
2. Run `docker exec <PORTAL_APP_CONTAINER> python scripts/import_students.py
   /app/data/$S.csv`, and note the pair it prints, `<E>/<I>`. `<E>` must
   equal `entry.first+n` from section 1, and `<I>` must be `<E>` plus
   `internal.first - entry.first` (`<E>/<E+100>` by default).
3. `rm <PORTAL_DIR>/data/$S.csv`.
4. Re-run the section 1 audit. It must print `ok`.

**e. Policy.** `scripts/apply_headscale_policy.sh --verbose` (dry run, full
diff), in a private terminal whose output you do not keep: the full diff names
roster logins, which the default summary leaves out. The diff removes nothing
and adds exactly two rules, one with `"src": ["$S@"]` and one with
`"dst": ["$S@:*"]`. Any other change means stop and go to 6i. The
dry run reads the portal's recorded protected VLANs with the portal image's
own `scripts/record_protected_vlans.py --show`, which is why the portal is
upgraded (section 2) before any dry run of this release: against an older
portal it prints `not checked: the protected VLANs the portal records` and
never reports nothing to do there. Then
run `--apply`; it must end with `verified: the jumpbox lists every roster
device as a peer.` Then run the access check.

**f. VPN client.** Create a one-hour pre-auth key for `$S`. Join one client
with `--accept-routes`, from a machine that is not on the staging tailnet.

**g. Deploy.** Register `$S` at `/register` and deploy the group.

**h. Pass criteria.** Pass only if all of these hold. Derive the networks
and gateways of `<E>` and `<I>` (and of another roster student's pair
`<X>`/`<Y>`) from the layout, on the operator machine:

```bash
python3 -c 'import sys; sys.path.insert(0, "scripts"); import jumpbox_netgen as ng; b = ng.parse_bands(sys.argv[1]); [print(t, ng.gateway(t, b)) for t in map(int, sys.argv[2:])]' '<VLAN_BANDS value>' <E> <I> <X> <Y>
```

Each line is a tag and its gateway `<address>/24`: call them `<E-gw>`,
`<I-gw>`, `<X-gw>` and `<Y-gw>`, and the /24s they lie in the entry,
internal and foreign networks (with the default bands, `<E-gw>` is
`10.<E>.0.1` and `<I-gw>` is `10.<E>.1.1`).

- The production jumpbox's lease file holds the entry machine's two leases
  and the plain machine's one.
- The client reaches (ping and tcp/22) the entry machine on the entry
  network and both machines on the internal network, and both gateways
  `<E-gw>` and `<I-gw>` answer ping.
- Neither `<X-gw>` nor `<Y-gw>` answers.
- **No egress, no jumpbox SSH.** From the plain machine, on its Proxmox
  node, `qm guest exec <plain-machine-vmid> --timeout 20 -- sh -c 'ping -c2
  -W2 <mgmt-gateway>; nc -w3 -z <proxmox-node-mgmt-address> 8006'` gets no
  reply and no connection, and the counter in `sudo nft list table inet
  jumpbox_lab_egress` rises. `qm guest exec <plain-machine-vmid> --timeout
  20 -- sh -c 'nc -w3 -z <I-gw> 22'` (the address, without `/24`) fails too
  (staff-only SSH), and the `jumpbox_ssh` drop counter rises.

**i. Cleanup, on a pass and on a failure alike.** Skip any item whose part
never ran; the verification in item 8 always runs.

1. Destroy the deployment through the portal.
2. Delete `$S`'s node(s), then the user, in Headscale.
3. Run:

   ```bash
   docker exec <MYSQL_CONTAINER> sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql -u"$MYSQL_USER" "$MYSQL_DATABASE" -e "
     DELETE FROM student_whitelist WHERE login_id=\"'"$S"'\";
     UPDATE users SET entry_vlan_tag=NULL, internal_vlan_tag=NULL, disabled=1 WHERE login_id=\"'"$S"'\";"'
   ```

   The user row is kept, disabled and untagged, because its destroyed VM
   records reference it. Each run leaves one such row, which is not on the
   roster and so is never exported or granted.
4. Run `scripts/apply_headscale_policy.sh --verbose` (dry run) in a private
   terminal: its diff removes exactly the two `$S` rules and adds nothing.
   Then run `scripts/apply_headscale_policy.sh --apply`; it ends with
   `verified: the jumpbox lists every roster device as a peer.` Then run the
   access check.
5. Re-run the section 1 audit. It must print `ok`.
6. If 6a added the temporary group, remove it and restart `vm-automation`
   as in 6a.
7. `rm -f <PORTAL_DIR>/data/zz-smoke*.csv`.
8. **Verify nothing remains.** All of these must hold:
   - `SELECT COUNT(*) FROM student_whitelist WHERE login_id LIKE
     'zz-smoke%'` is `0`;
   - `SELECT COUNT(*) FROM vm_records WHERE student_name LIKE 'zz-smoke%'
     AND destroyed = 0` is `0`;
   - `SELECT COUNT(*) FROM users WHERE login_id LIKE 'zz-smoke%' AND
     (entry_vlan_tag IS NOT NULL OR disabled = 0)` is `0`;
   - `headscale users list -o json | jq '[.[] | select(.name |
     startswith("zz-smoke"))] | length'` and the same filter on `headscale
     nodes list -o json` (by `.user.name`) both print `0`;
   - `headscale policy get | grep -c 'zz-smoke'` prints `0`;
   - `ls <PORTAL_DIR>/data/zz-smoke*.csv` finds nothing;
   - `grep -c zz-internal-vlan-smoke <PORTAL_DIR>/templates.yaml` prints
     `0`.
9. `scripts/term_changeover.sh <canvas-export>.csv` (dry run) reports every
   stage complete.

If 6h failed, roll back (section 8).

## 7. Inter-VLAN drop (J2), only after the J1 evidence gate

J2 is the drop table `jumpbox_configure.sh --isolate-vlans` installs
(`docs/JUMPBOX.md`, "VLAN isolation"). It comes after the changeover and is
gated on evidence, not on the window, so it may follow days later. **The J1
evidence gate**, all three of which must hold:

- J1 has been read after at least 7 days (counters and `journalctl -k --grep
  jb-xvlan`), and every cross-VLAN flow maps to staff or test traffic, with
  zero legitimate student or group flows.
- The site owner has accepted that reading in your change record.
- The `--allow-vlans` list for KOTH or staff VLANs is decided, possibly
  empty.

Until all three hold, J2 is not installed, and **no lab whose isolation
relies on J2 (such as a two-machine Active Directory lab) is enabled**. The
lab egress table from section 3 is already in place either way.

Record J1 first: `sudo sh -c 'nft list table inet jumpbox_vlan_isolation >
/root/j1-before-j2.nft'` if the J1 table exists, otherwise "no J1". On the
converged jumpbox, the dry run of `sudo jumpbox/jumpbox_configure.sh
--isolate-vlans [--allow-vlans <list>]` must report netplan, dnsmasq and the
lab egress table unchanged before `--apply --no-try --isolate-vlans
[--allow-vlans <list>]`.

J2 holds one counted drop, VLAN to VLAN. `--allow-vlans` exempts the listed
VLANs from it in both directions, and never opens the management side or
the internet, which the lab egress table keeps closed. Verify:

- `sudo nft list table inet jumpbox_vlan_isolation` shows `iifname "vlan*"
  oifname "vlan*" counter drop` (after any `--allow-vlans` accept rules).
- `systemctl is-enabled jumpbox-vlan-isolation.service` prints `enabled`.

Then run the access check. **Only after J2 is applied and the access check
shows no student reaching another student's networks may the labs that rely
on it be enabled.**

## 8. Rollback, if any check fails

**Decide first: forward fix or rollback.** Do this before undoing anything,
whichever section failed (sections 2-7 and the rollback in section 9 both
start here). Rolling back is not free once students have used the new
release. The backward direction of item 3 returns Headscale, the roster and
the database to their state at the changeover and puts the previous release
back, so whatever students were given since is undone: devices they enrolled
with the incoming roster's keys no longer exist in the restored Headscale
database, their lab deployments are no longer in the restored database (and
so are no longer tracked by the portal, while the VMs may remain on Proxmox
until you destroy them), and the networks and access they were told to use
change back to the outgoing layout. Section 9's rollback likewise withdraws
the narrowed policy students are already working under.

- **Before students have used the new release,** roll back whenever a check
  fails.
- **After they have,** prefer a forward fix wherever the fault can be
  corrected in place (item 3, "Forward to the incoming roster", a policy or
  route correction, a template fix). Roll back only when no forward fix is
  known and the access check shows a student losing their own `/24` or
  reaching another student's networks (`L > 0` or `F > 0`). Pause player
  access first, and tell students that their enrolled devices and deployments
  will not survive.
- **Group and KOTH access stays closed** until the policy and the jumpbox
  firewall in force actually enforce the isolation (section 9, step 5's
  checks pass). A restored older policy or a rolled-back jumpbox table may
  not; reopening those labs on top of it exposes the internal networks.
- **If the jumpbox was tagged or re-enrolled after stage 1's backup**
  (section 9, step 2; `docs/JUMPBOX.md`, "Tagging a jumpbox that joined
  untagged"), the restored Headscale database predates that change: it may
  lack the tag, or not know the jumpbox's new node at all. Before reopening,
  match the jumpbox's own identity to the restored database. On the jumpbox,
  `tailscale status --json` gives `Self.PublicKey` and `Self.TailscaleIPs`;
  in `headscale nodes list -o json` the jumpbox's `node_key` and IP addresses
  must be the same, the node must be online, `tags` must contain
  `tag:jumpbox`, and `headscale nodes list-routes` must serve every `/24`. If
  any of that differs, tag or re-enroll it again against the restored
  database before any student is told the VPN is open.

Then establish what ran: which of sections 2-7, and for section 5 which
changeover stages completed and which lines they printed. Each file a stage
replaced was printed as `backup:` (copied back on rollback) or
`absent-before:` (the file the stage created is deleted on rollback). Stage
1 printed lines only if it changed Headscale, stage 2 only for a roster file
it replaced, stage 3 a MySQL dump only if it purged and seeded, and stage 4 a
`backup:` line only if it installed a policy. Then undo, newest first, in
this order, skipping any item whose section never ran.

1. **Smoke test.** Run 6i in full, including its item 8 verification.
2. **J2.** If section 7 ran:

   ```bash
   sudo systemctl disable --now jumpbox-vlan-isolation.service   # ExecStop deletes the table
   sudo rm -f /etc/nftables.d/jumpbox-vlan-isolation.nft /etc/systemd/system/jumpbox-vlan-isolation.service
   sudo systemctl daemon-reload
   sudo nft list table inet jumpbox_vlan_isolation   # must fail: no such table
   ```

   If J1 existed in section 7, restore it with `sudo nft -f
   /root/j1-before-j2.nft`. Then `sudo nft list table inet
   jumpbox_vlan_isolation` shows J1's log-only rules and no drop rule. J1 is
   transient, as it was before.
3. **The changeover (section 5), if any stage of it ran.** Choose one
   direction, and record which in your change record:
   - **Back to the outgoing roster.** Follow `docs/TERM_CHANGEOVER.md`
     "Rollback" with every `backup:` and `absent-before:` line section 5
     recorded, in its order:
     1. Restore Headscale as one set with Procedure R: the database, key ID
        index and key CSV (stage 1) and the policy file (stage 4), all with Headscale
        stopped. A key file printed `absent-before:` is deleted, not left
        behind. Then start Headscale, run `policy check`, and read
        `headscale users list` and the staff and infrastructure nodes. If
        stage 4 printed no backup, Procedure R checks that the live policy
        file matches section 1's record instead.
     2. Undo the local and production roster CSVs (stage 2) with
        `undo_file`, each from its own line: `backup:` copies the old file
        back, `absent-before:` deletes the incoming one.
     3. Restore MySQL from the dump, but only if stage 3 purged and seeded.
        Restart `vm-automation` and wait for `healthy`.
     4. Check. Run `scripts/headscale_peer_watchdog.sh` once: it reads the
        restored portal and logs `ok`, or restarts Headscale once and logs
        `recovered`. This release's `scripts/term_changeover.sh
        <outgoing-canvas-export>.csv` dry run reports stages 1-3 `nothing to
        do` if the backup had a key ID index. Otherwise it previews reissuing
        the legacy rows. After item 5 the access check matches the section 1
        baseline.

     Never restore the policy file alone, or start Headscale between
     restoring the database and the policy. If the policy must instead be
     re-rendered, do that only with the restored set running and the
     previous release deployed, from that release's checkout, after item 5.
   - **Forward to the incoming roster.** Fix the cause, then run
     `scripts/term_changeover.sh --apply <canvas-export>.csv` again.
     Completed stages are no-ops, the preflight runs first, and stage 4 must
     end with the verified peer line. Verify all four stages: the dry run
     reports every stage, including stage 4, `nothing to do`; the section 1
     audit prints `ok`; and the access check matches the post-changeover
     baseline. Nothing else in this list is undone in this direction unless
     the failure was in sections 2-3.
4. **Jumpbox network files.** If section 3 ran, pause player access, drain
   group and KOTH deployments, and wait for in-progress deployments to
   finish. On the operator host run `scripts/apply_headscale_policy.sh
   --invalidate-protection` before changing or restoring the jumpbox. Stop
   if it fails. Do not run another policy apply until the rollback is
   complete. The portal refuses new group and KOTH deploys even if it still
   has their internal VLANs on record.

   Then, from the console (the VLAN list in the `ip link del` line is the
   default bands' difference; use the VLANs section 3 added):

   ```bash
   sudo rm /etc/netplan/60-jumpbox-vlans.yaml /etc/dnsmasq.d/jumpbox.conf /etc/sysctl.d/90-jumpbox-router.conf
   sudo cp -a /root/jumpbox-before/netplan/. /etc/netplan/
   sudo cp -a /root/jumpbox-before/dnsmasq.conf /etc/dnsmasq.conf
   sudo cp -a /root/jumpbox-before/dnsmasq.d/. /etc/dnsmasq.d/
   sudo netplan apply
   for n in $(seq 201 299) 500; do sudo ip link del "vlan$n" 2>/dev/null; done   # netplan apply leaves removed VLANs up
   sudo ip addr del 10.100.1.1/24 dev vlan200 2>/dev/null
   sudo systemctl restart dnsmasq
   ```

   The lab egress table, the staff-only SSH filter and the dnsmasq open-file
   drop-in stay: they do not depend on the bands, and lab egress stays
   closed. Verify:
   - `ip -br addr | grep -c '^vlan'` equals `/root/vlan-count-before`.
   - `ip -br addr show vlan200` lists only `10.200.0.1/24`.
   - `systemctl is-active dnsmasq; systemctl is-active tailscaled ||
     systemctl is-active snap.tailscale.tailscaled` prints `active` twice.
   - `tailscale status` shows the subnet route.

   **Restore the section 1 Proxmox backup instead** if any of these happens:
   - management access cannot be regained from the console;
   - any check above fails after one retry;
   - `nft list tables` shows a table other than Tailscale's, `jumpbox_ssh`,
     `jumpbox_lab_egress` and `jumpbox_vlan_isolation`;
   - the cause of the failure cannot be attributed to the files above.

   A VM restore reboots the jumpbox, which clears J1 (reload it from
   `/root/j1-before-j2.nft`, which the backup contains) and the current DHCP
   leases. It also removes the lab egress table and the staff-only SSH
   filter, which postdate the backup. `jumpbox_configure.sh` refuses the
   restored hand-built box, so load the egress table on its own, from the
   console:

   ```bash
   # The protection file survives in the backup if section 9 ran; otherwise write
   # {"vlans": [], "staff_ips": []} to it first.
   python3 jumpbox/jumpbox_netgen.py lab-egress --protection /etc/jumpbox/tailnet-protection.json \
     | sudo tee /etc/nftables.d/jumpbox-lab-egress.nft >/dev/null
   python3 jumpbox/jumpbox_netgen.py lab-egress-unit | sudo tee /etc/systemd/system/jumpbox-lab-egress.service >/dev/null
   sudo nft -c -f /etc/nftables.d/jumpbox-lab-egress.nft && sudo systemctl daemon-reload \
     && sudo systemctl enable --now jumpbox-lab-egress.service
   ```

   The unit switches IP forwarding on once the table loads; until then the
   restored jumpbox forwards nothing if its own sysctl files no longer enable it.

   To reopen group and KOTH access with this release, restore the staff-only
   SSH filter and run `scripts/apply_headscale_policy.sh --apply` from the
   operator host after the jumpbox, portal and Headscale are all restored.
   Run section 9 step 5 before resuming player access. If you restore only
   individual access, leave group and KOTH access closed; the portal
   refuses those deployments until the protection is verified again.
5. **Portal.** If section 2 ran, redeploy the previous release. This item
   is the rollback procedure from 2.0.0 to 1.1.0 for the portal; the other
   documents point here. A code rollback alone is not enough:
   - **Drain the staff-only labs first, while this release still runs.** The
     previous release ignores `admin_only`, so it would show those groups to
     students and let members destroy their labs, and it would import a
     failed-deploy survivor line without its `staff_managed` field. Have an
     admin destroy every live staff-managed deployment (`SELECT vmid FROM
     vm_records WHERE staff_managed AND NOT destroyed` returns nothing), and
     check that no line in the survivor files (`data/untracked-survivors.jsonl`
     and `.importing`, or `UNTRACKED_SURVIVORS_FILE`) carries
     `"staff_managed": true`: let this release import it and destroy the
     deployment, or destroy the guest by hand and remove its line.
   - **Switch the catalog** to a `templates.yaml` without the `admin_only`
     groups, with the portal stopped.
   - **Keep the migrated database and `data/`**, survivor files included:
     the previous release runs on the migrated schema and imports the
     survivor files. Restore no pre-upgrade backup unless a migration itself
     failed and nothing has been written since. Item 3 restores only what the
     changeover changed.
   - **Restore the layout setting.** The previous release reads the
     layout as `JUMPBOX_VLAN_BANDS` and ignores `VLAN_BANDS`, so in `.env`
     and in the previous release's `scripts/site.env` delete `VLAN_BANDS`
     and restore `JUMPBOX_VLAN_BANDS` to the pre-upgrade layout recorded in
     section 2, step 1 (leave it out where it was unset).

   Then recreate `vm-automation`, and check that the export
   (`.config.jumpbox_vlan_bands` in that release) prints the old band
   string. If item 3 re-renders the policy from the previous release, do it
   now.
6. Run the access check. It must match the section 1 baseline after a
   backward rollback, or the post-changeover baseline after a forward
   recovery.

The release itself needs no database rollback: stored tags never change.
Only the changeover (section 5) changes the database, and item 3 restores
it. A half-rolled-back state, where the portal and the jumpbox use
different bands, only leaves internal VLANs unreachable; no student can
reach another student's networks.

## 9. Group and KOTH internal-network isolation (Proxmox)

On Proxmox, a group's or KOTH game's internal network is reached only by
pivoting through a host on its entry network. It is not enforced on the cloud
backends or through another VPN. A lab whose student-facing hosts sit on a
group or KOTH internal network must move them to the entry network first, and
`scripts/migrate_add_protected_vlans.py` must have run before the new portal
started. Do it after the changeover (section 5), once the new term's groups
and KOTH games are created: the changeover purged the old ones, and the
protected VLANs are derived from the groups and games that exist when
`apply_headscale_policy.sh --apply` runs. **Re-run
`scripts/apply_headscale_policy.sh --apply` whenever a group or a KOTH game
is created later, before it is deployed, and after a game ends**; until then
the portal refuses its deployment. One maintenance window, in this order:

1. **Pause player access.** End running KOTH games and destroy group
   deployments, and announce the window. The new portal refuses Proxmox
   group and KOTH deployments until step 3 has recorded and verified their
   internal VLANs, so none can start in between.
2. **Prepare the jumpbox.** It must be staff-only: `jumpbox_configure.sh
   --apply --ssh-staff-only` with `JUMPBOX_SSH_STAFF_IPS` naming no student
   device, no student login and no proxy service on it (`docs/JUMPBOX.md`,
   "Staff-only SSH"). In the operator's `scripts/site.env`, set
   `JUMPBOX_TAILNET_STAFF_IPS` to the staff devices that need the internal
   networks and, when KOTH runs, the portal host's tailnet address. Each of
   those devices' users (for the portal host, a dedicated non-roster user
   such as `portal@`) must also be in the base policy's `group:staff`: the
   exemption only stops the jumpbox dropping their traffic, and the staff
   rule is what grants them the lab networks (`docs/JUMPBOX.md`, "Lab
   egress").
   `JUMPBOX_TS_ROUTES` must already be gone (section 3 removed it; the script
   refuses to run while it is set). `JUMPBOX_SSH` must have passwordless
   `sudo`. The jumpbox must also be a tagged node, or Headscale treats it as
   a node of its user and a staff user's jumpbox gets the staff rule. Check it
   as section 3 describes. If it prints `None`, tag it in place on the
   verified node ID with `headscale nodes tag` and check both Headscale and
   the jumpbox, exactly as `docs/JUMPBOX.md` "Tagging a jumpbox that joined
   untagged" describes. That keeps the jumpbox on the tailnet. Re-enrolling
   it (the fallback in that section) takes every lab off the tailnet until
   it is rejoined and its routes are served again, so it needs a longer
   window: drain individual labs as well as group and KOTH, and keep new
   deployments disabled by your own site procedure (the portal has no switch
   for it), and run the access check once the routes are served again, before
   step 3.
3. **Install and verify the firewall, then load the narrowed policy.**
   `scripts/apply_headscale_policy.sh` (dry run), then `--apply`. It
   derives the protected VLANs and checks the staff exemptions and the
   jumpbox; installs `/etc/jumpbox/tailnet-protection.json`, the lab egress
   table and its unit on the jumpbox and verifies the loaded table (this
   reload also hands IP forwarding to the unit); only then installs,
   reloads and verifies the Headscale policy and the jumpbox's peers; and
   finally records the protected VLANs in the portal. A failed apply does
   not reopen a closed deploy gate. Keep the Headscale watchdog running to
   renew verification (`docs/JUMPBOX.md`, "Headscale peer watchdog").
   Then, on the jumpbox, `sudo nft list table inet
   jumpbox_lab_egress` shows the `tailnet_internal` set listing `vlan<tag>`
   for every protected VLAN the apply printed, the `tailnet_staff_v4` and
   `tailnet_staff_v6` sets listing `JUMPBOX_TAILNET_STAFF_IPS`, and, ahead of
   the two vlan rules from section 3, the staff accepts and the two
   `tailnet_internal` counter drops, one each way.
4. **Replace the routes on every Proxmox router, staged.** On the jumpbox,
   advertise the per-VLAN routes beside the aggregate:
   `sudo tailscale set --advertise-routes="10.0.0.0/8,$(python3
   jumpbox/jumpbox_netgen.py routes --bands "$VLAN_BANDS")"`; approve them
   unless `autoApprovers` covers them (`headscale nodes approve-routes
   --identifier <id> --routes "10.0.0.0/8,<the same list>"`); verify with
   `headscale nodes list-routes` that every `/24` is served. Only then
   withdraw the aggregate: `sudo jumpbox/jumpbox_configure.sh --apply
   --tailscale` (it advertises exactly the per-VLAN list) and, without
   `autoApprovers`, `approve-routes --routes "<the list>"`. On a jumpbox
   the configure script does not manage, run the same `tailscale set` with
   the list alone.
5. **Verify before reopening** (`docs/STAGING.md` section 7 has the
   commands): a student reaches their own entry and internal networks; a
   group member and a KOTH player reach the entry network and not the
   internal one, and do through a pivot on an entry host; listed staff
   reach the internal networks; the portal's KOTH service probes see every
   box. Then reopen.

**Rollback**, in the reverse order, with player access paused: drain
group and KOTH labs, wait for in-progress deploys to finish, and run
`scripts/apply_headscale_policy.sh --invalidate-protection` from the
operator host before changing the jumpbox or the policy. Stop if it fails.
The current portal refuses new group and KOTH deployments until you
successfully re-apply protection. On the jumpbox advertise `10.0.0.0/8`
beside the list, approve it, then withdraw the list. Re-apply the previous
release's policy with its own `apply_headscale_policy.sh`. If it reaches
its final record step against the current portal, that step fails: the
old script sends VLAN tags without live verification. If the policy and
peer checks succeeded and only the record failed, this is expected. The
portal keeps group and KOTH deploys closed. Stop on any earlier error.
Then write `{"vlans": [], "staff_ips": []}` to the
protection file and re-run `jumpbox_configure.sh --apply` (or reload the
table rendered from it), which leaves the lab egress table without the
tailnet drop; roll the portal back (`protected_vlans` is ignored by the
previous release). Verify and reopen individual access only. If you keep
or restore the current portal, restore the staff-only SSH filter, run
`scripts/apply_headscale_policy.sh --apply` and repeat step 5 before
reopening group or KOTH access. If you downgrade to a release without the
live check, keep those labs unavailable by site procedure instead. Follow
section 8, "Decide first", before starting and before reopening. It explains
when to roll back and what to check if the jumpbox was tagged or re-enrolled.
