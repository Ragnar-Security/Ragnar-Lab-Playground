# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Every release section has an `### Upgrade notes` subsection. It lists what an
operator must do when upgrading a running deployment: migrations, new or
changed environment variables, breaking changes, and anything to check
afterwards. The release workflow refuses to publish a version whose section
lacks it (`scripts/release_notes.py`), and the GitHub Release shows it.

## [Unreleased]

### Security

#### Lab access

- `/create` now uses the same rule as the launch page. Before, a student
  could deploy a hidden lab by posting its name: a disabled lab, a lab
  assigned to other students, a KoTH arena box, or a group lab without a
  group.
- A hidden lab and an unknown name get the same answer: 403 "This lab is not
  available to you." Staff-only labs get this answer too. Thus a student
  cannot find hidden lab names by guessing.
- The portal checks access again after it gets the deploy lock. It refuses a
  lab that became disabled, or assigned to other students, during the wait.
- Anonymous visitors of `/templates` see only the labs that a student with no
  assignments and no group sees. Admin access does not change.
- Assignment names must match a lab name exactly. Before, on MySQL, an
  assignment with a different letter case could open a restricted lab to all
  students.
- Display names in `templates.yaml` must be unique, ignoring case. The admin
  template listing shows duplicates. The portal does not list or deploy
  either lab until you fix the duplicate.
- Extend and Destroy act only on the deployment with the exact name. Before,
  `_`, `%` or a different letter case could select another lab of the same
  student. They never act on a KoTH machine for a student.
- The KoTH player page does not get the arena's deployment group name.

#### Term changeover and key rotation

- The changeover expires the pre-auth keys that it replaces. It expires an
  old key only after the new key is live and delivered. A dry run shows how
  many keys it will expire.
- If only the keys change (same students, same SIS IDs), stage 3 updates the
  keys in place. It does not purge accounts, VM records, assignments or KoTH
  history.
- The Headscale helper records each user's old key IDs before it creates
  keys. It never records key values. If a run fails, the helper expires the
  new keys that were not delivered. If a run stops unexpectedly, the next
  `--apply` expires those keys first. If this cleanup fails, fix the cause
  and run `--apply` again.
- If Headscale reports a key in the key file as expired or unknown, stage 1
  replaces the keys of all roster users.
- Key rotation also replaces `students_with_keys.csv` on the Headscale host.
  Thus a later changeover does not load expired keys into the portal.
- Rotation, the changeover, the helper and the policy stage use one lock,
  `.rotate.lock`, on both hosts.
- The changeover refuses an export that contains `HEADSCALE_KEEP_USER`, a
  `HEADSCALE_STAFF` login, or a login with characters other than letters,
  digits, `.`, `_` and `-`. It refuses before it changes anything.
- All stages read one private copy of the Canvas export. The Headscale host
  checks its SHA-256 before the helper reads it. The host runs the helper
  only from a sealed memory file.
- The roster purge is one transaction. The pre-purge database dump must be
  complete.
- The portal roster's group is a new setting, `PORTAL_ROSTER_GID` (default
  `1000`). Both tools check the owner, group and mode of the delivered file.
- The Headscale key file must belong to the SSH account. The changeover sets
  its mode to `0600`.
- No tool prints a pre-auth key. The tools show counts of students; use
  `--verbose` to show logins.
- The roster and database backup notices tell you that the backup contains
  live keys. `docs/TERM_CHANGEOVER.md` ("Backup retention") tells you how to
  delete old backups.
- For a missing SSH host key, the advice now tells you to compare the
  fingerprint with the one on the host's console.
- The restore steps in `docs/TERM_CHANGEOVER.md` keep the MySQL password off
  the command line and stop at the first failed command.

#### Deployment and configuration

- The database healthcheck no longer puts the MySQL root password on the
  command line. Before, any local user could read it in the process list.
- `setup-production.sh` keeps all values when you keep an existing `.env`.
  Before, it made a new `SECRET_KEY` and new MySQL passwords, and the app
  could not open its database. It now asks for a Proxmox API token first; a
  password is only a fallback.
- The app does not start if the Proxmox token settings are malformed. Error
  messages and logs never show the token secret.
- `scripts/init_db.py` refuses `SEED_TEST_STUDENT=1` in production. That
  account has a published password.
- The student import and roster scripts show counts, not logins or SIS IDs.
  Database errors do not show values that can contain pre-auth keys.
- `scripts/deploy_auth.sh` makes `.env` owner-only before it writes a secret
  to it.
- `scripts/preflight_env.py` checks the Proxmox token settings. It warns if
  other users can read or write `.env`.

#### Jumpbox and Headscale policy

- `jumpbox_accounts.sh create` reads only the `SIS Login ID` column. Before,
  a roster with more columns put whole rows, pre-auth keys included, on
  `useradd` command lines.
- It writes the initial passwords to a mode-0600 file in a root-only
  directory (default `/root/jumpbox-credentials`). Each account stays locked
  until its password is recorded.
- In a dry run, `jumpbox_configure.sh` does not show the content of files
  that can contain secrets, for example a netplan file with Wi-Fi passwords.
- `jumpbox_configure.sh` reads the Tailscale auth key only from standard
  input. It deletes the key file when the run ends. If the run is killed, the
  next run deletes the key file.
- `apply_headscale_policy.sh` shows a summary of the policy changes and a
  count of missing devices. Use `--verbose` to see the full diff and the
  device names.
- `apply_headscale_policy.sh` sends the policy over SSH into a private
  temporary file. It checks the file's SHA-256 before it installs the
  policy. The backup has mode `0600`.
- `headscale_peer_watchdog.sh` logs the number of missing devices, not their
  names, unless `HEADSCALE_WATCHDOG_VERBOSE=1`.

### Upgrade notes

Do these steps when you upgrade from 2.0.0.

#### Before you upgrade

1. Run `python3 scripts/preflight_env.py .env`. Fix every error that it
   reports before you upgrade.
2. If you use a Proxmox API token, set these values:
   - `PROXMOX_TOKEN_ID`: the token name only (the part after the last `!`);
   - `PROXMOX_USER`: the token owner (any user ID that Proxmox accepts);
   - `PROXMOX_TOKEN_SECRET`: the UUID that Proxmox generated.
3. Remove `SEED_TEST_STUDENT` from the production `.env`. If a test student
   was ever seeded on live storage, disable that account
   (`docs/PRODUCTION_DEPLOYMENT.md`, "First-Time Setup").
4. Make sure that group `1000` on the portal host is a dedicated service
   group. Check both supplementary members (`getent group 1000`) and
   accounts with it as primary group (`getent passwd | awk -F: '$4 == 1000'`).
   If a person's account has it, set `PORTAL_ROSTER_GID` in
   `scripts/site.env` to a dedicated group. Add that group to the
   `vm-automation` service with `group_add` (`docs/TERM_CHANGEOVER.md`,
   "The roster's group").
5. In the admin template listing, look for display names that differ only in
   letter case. Rename one lab of each pair, and move its assignments first.
   If you do not, students cannot deploy either lab.
6. If you copied `JUMPBOX_CREDENTIALS_FILE=./jumpbox-credentials.csv` into
   `scripts/site.env` from the example, remove that line.

#### After you upgrade

1. Recreate the database container to use the new healthcheck. Use your
   normal production Compose files (for example through `COMPOSE_FILE`):
   `docker compose up -d db`. If no host client uses the published database
   port (`DB_PORT`, default `3306`), think about removing that publish
   (`docs/PRODUCTION_DEPLOYMENT.md`, "Database port").
2. If you changed the app container's groups (step 4), recreate the service
   with the same Compose files: `docker compose up -d vm-automation`. A
   restart keeps the old groups.
3. Before the first changeover with `--apply`, do a dry run. The first run
   expires old keys that earlier runs or rotations left live. The dry run
   shows how many.
4. Delete backups older than `KEY_DAYS` in `REMOTE_BACKUP_DIR` and
   `.git/term-changeover-backups/`.

#### Changed behavior

- `/create` returns 403 for a hidden lab name. Before, it deployed the lab
  or returned "not found".
- Assignments do not follow a lab rename. Before you rename a lab in
  `templates.yaml`, assign its students to the new name. Then clear the old
  name.
- The changeover skips Canvas rows without a SIS User ID. It refuses an
  export with a repeated login, or with a login that contains characters
  other than letters, digits, `.`, `_` and `-`.
- `jumpbox_accounts.sh create` no longer writes
  `./jumpbox-credentials.csv`. Find the passwords in
  `/root/jumpbox-credentials/` or in `JUMPBOX_CREDENTIALS_DIR`. A
  `JUMPBOX_CREDENTIALS_FILE` must be an absolute path to a new file, in a
  root-owned directory with mode `0700`.
- `jumpbox_configure.sh` refuses to run while `JUMPBOX_TS_AUTHKEY` has a
  value. Unset it, and send the auth key to `--authkey-stdin`
  (`docs/JUMPBOX.md`, section 3).
- The Tailscale key file is now in `/run/jumpbox-ts-authkey/` (for a snap
  install, in the snap's common directory), not in a temporary directory.
  `JUMPBOX_TS_KEY_DIR` changes its location. That directory, and each
  directory above it, must belong to root, and only root can write to them.
  To join Headscale, the jumpbox needs `flock` (util-linux).
- Scripts that read the full diff or the device names from
  `apply_headscale_policy.sh` or `headscale_policy.py diff` must use
  `--verbose`. To show device names in the watchdog log, set
  `HEADSCALE_WATCHDOG_VERBOSE=1` in `scripts/site.env`.
- `scripts/import_students.py` accepts `--verbose` to list students, and `-`
  to read the roster from standard input.
- Headscale 0.27's `preauthkeys expire` takes the key as an argument. Thus,
  while the call runs, the old key is on that one command line in the
  Headscale container. This occurs only after the key is replaced.

## [2.0.0] - 2026-12-12

The first stable 2.0 release includes rc.1, rc.2 and rc.3.

### Fixed

#### Term changeover

- `scripts/term_changeover.sh` sends its own `headscale_term_changeover.sh`
  and the roster over one SSH connection. The Headscale host checks the
  helper's SHA-256 before changing anything. It runs the helper from a sealed
  memory file and writes neither file to disk. Stage 1 prints the verified hash.
- When stage 1 needs to change Headscale, even if users only depart, dry-run
  stages 2–4 show what they will do once the new keys arrive. The dry run exits 0
  with `Changes pending; run --apply.` If nothing changes, it still reports
  `Changeover complete. Every stage has nothing to do.`
- The dry run, like `--apply`, refuses a directory, symbolic link or unreadable
  file at `students_with_keys.csv`. It no longer treats those as a missing file.

### Upgrade notes

#### Before you upgrade

1. From 1.1.0, follow the rc.1 steps with the rc.2 and rc.3 corrections.
   From rc.1 or rc.2, also follow the rc.3 term changeover notes.
2. The changeover requires Linux and Python 3.8 or later with
   `os.memfd_create` on the Headscale host. It stops before stage 1 otherwise.

#### After you upgrade

1. From rc.1, rc.2 or rc.3, pull the image and restart the portal.
   No schema migration or new setting is required.
2. Keep `headscale_term_changeover.sh` in `HEADSCALE_DIR` until you no longer
   need to roll back. The 1.1.0 and release-candidate checkouts still run it.

#### Changed behavior

- 2.0.0 no longer runs the helper installed in `HEADSCALE_DIR`. It ignores
  `HEADSCALE_SCRIPT` in `scripts/site.env`; remove that setting.

## [2.0.0-rc.3] - 2026-12-12

### Changed

- Publishing a release takes one approval. The GitHub Release job waits for
  the approved image and attestation jobs. It needs only the workflow token's
  `contents: write`, not a separate `release` environment approval.

### Fixed

#### Term changeover

- `scripts/term_changeover.sh --apply` prepares local `data/` (mode `0755`),
  the local backup directory even in a linked worktree, and the portal backup
  directory before stage 1. It makes no changes to Headscale if the portal
  host has no writable `data/`.
- Preflight refuses a symlinked `data/` or a live roster or key file that is
  a link or is unreadable. It creates and removes a probe in each staging and
  backup directory on each host, including a group-1000 probe on the portal.
- `scripts/term_changeover.sh`, `scripts/build_students_merged.py` and
  `scripts/convert_canvas_roster.py` write rosters, key files and backups with
  mode `0600`. The portal roster stays `0640`, group `1000`. A roster with the
  right content but wider permissions is replaced.
- Backups and staging copies use new owner-only files from `mktemp`. The
  changeover stages the roster in private `data/.changeover/` and removes the
  staging copy if delivery fails. Rollback uses a new owner-only file, not a
  reusable `.restoring` file. Git ignores the staging directory and old and
  new temporary, partial and restore names, including `.tmp` and `.restoring`.
- `scripts/headscale_term_changeover.sh --apply` creates a `0600` staging file
  before removing any user. A user or key error stops the run and leaves the
  live `students_with_keys.csv` unchanged. The helper replaces it only when
  the new file is complete.
- A failed whitelist seed logs only the error class. The production and
  development database engines hide bound values, including pre-auth keys.
- `scripts/term_changeover.sh`, `scripts/headscale_term_changeover.sh`,
  `scripts/sync_template.sh` and `setup-production.sh` are executable again.

#### Runbooks

- All shipped Compose files have passed `KOTH_*` settings since rc.1. Unset
  settings keep their defaults. See `docs/KING_OF_THE_HILL.md` and the README.
- Keep failed-deploy survivor files in `data/` through upgrades, rollbacks
  and database restores. Include them in the backup archive: they can name
  guests that still run without a database record.
- `docs/PRODUCTION_DEPLOYMENT.md` and `docs/DEPLOY-FROM-RELEASE.md` point to
  `docs/INTERNAL_VLAN_ROLLOUT.md`, section 8, item 5, for rollback to 1.1.0.
  It covers staff-only labs, the catalog, the database and `data/`, and
  `JUMPBOX_VLAN_BANDS` in both environment files.
- The changeover purges the outgoing term's groups and KOTH games. Apply
  protection after the new groups exist. Reapply it whenever you add a
  group or game. Jumpbox adoption in section 3 of the rollout runbook
  loads only the two VLAN rules. Check `tailnet_internal` drops and
  `tailnet_staff_v4` after the protection apply in section 9.
- The preflight needs the upgraded portal's `config.vlan_bands` export.
  Run it at the point shown below. `scripts/README.md` gives the VLAN
  pair audit command to run from the repository root.

### Upgrade notes

#### Before you upgrade

1. From 1.1.0, follow the rc.1 steps with the rc.2 corrections.
2. On the operator machine, check out the tag that matches the portal release.
   Run `scripts/term_changeover.sh` there, not from the deploy bundle, which
   does not ship it. Use a Linux filesystem, for example a checkout under
   the Linux home directory in WSL. See `docs/TERM_CHANGEOVER.md`.
3. Use `chmod 600` on the local `data/students_merged.csv` and any
   `students_with_keys.csv` on the Headscale host. Earlier runs could leave
   these files readable by other users. The next changeover also replaces them.

#### After you upgrade

1. From rc.1 or rc.2, pull the new image and restart the portal. No schema
   migration or new setting is required.
2. On the upgrade from 1.1.0, run `scripts/apply_headscale_policy.sh --preflight`
   **after** the portal upgrade and **before** jumpbox adoption and the
   changeover. It cannot pass against a 1.1.0 portal.

#### Changed behavior

- The changeover refuses Git Bash, MSYS, Cygwin and Windows-backed data,
  backup or temporary directories. Owner-only file modes do not protect the
  VPN keys there.
- Keep `data/students_merged.csv` untracked. It contains live VPN pre-auth
  keys. Never commit, push or force-add it. Students get their keys from the
  dashboard.

## [2.0.0-rc.2] - 2026-12-12

### Fixed

#### VLANs and jumpbox

- `scripts/audit_vlan_pairs.py` takes `--bands '<VLAN_BANDS value>'` to
  check pairs in a 1.1.0 export. It refuses a value that disagrees with a
  layout already in the export.
- On Ubuntu 24.04, the jumpbox check accepts systemd (PID 1) on a TCP
  listening socket shared only with `sshd`. It still refuses systemd on any
  other socket.
- With `JUMPBOX_SSH` set, a policy dry run checks the jumpbox's installed
  files, egress unit and loaded table. It lists differences or reports
  nothing to do. It also compares the portal's protected VLAN record
  without changing it. The changeover reports nothing to do only when
  neither the jumpbox nor the portal's record needs changes.
- The apply script and `scripts/headscale_peer_watchdog.sh` check both
  roster devices and nodes at `JUMPBOX_TAILNET_STAFF_IPS`. They restart
  Headscale once if a peer is missing. On Headscale 0.27.1, a missing
  portal peer could make every KOTH probe see closed services.

#### Labs and KOTH

- An admin deploying a Proxmox group lab, including a staff-only lab, needs
  the group's VLAN pair, not a personal pair. Students still need a personal
  pair even for a group deploy.
- KOTH deletion removes a draft or ended game and its destroyed VM records
  only if every VM is marked destroyed, no survivor file entry names its
  guests, and no deploy, end or cleanup is running. Creating another game
  uses the same check for ended games. An ended game holds its VLANs from
  other allocations until all its VM records are marked destroyed.

### Upgrade notes

#### Before you upgrade

1. From 1.1.0, use the rc.1 steps below. Run the pre-upgrade audit with
   `--bands "$NEW_VLAN_BANDS"`; the old export has no layout.
2. If you run KOTH, add the portal host's tailnet user to the base Headscale
   policy's `group:staff`. Verify the grant before probing lab services.
   See `docs/KING_OF_THE_HILL.md`, `docs/STAGING.md`, `docs/JUMPBOX.md` and
   `docs/INTERNAL_VLAN_ROLLOUT.md`.

#### After you upgrade

1. From rc.1, pull the image and restart the portal before running the
   policy check. No schema migration or new setting is required.
2. On the Headscale operator host, run `scripts/apply_headscale_policy.sh`
   without `--apply`. Expect nothing to do on the jumpbox or in the portal's
   record. It reads the record with the portal image's
   `scripts/record_protected_vlans.py --show`. If the portal is still old,
   the script checks the jumpbox but reports `not checked: the protected VLANs the portal records`.
   Upgrade the portal first. Run again with `--apply` if the dry run
   reports a difference.
3. Reinstall `scripts/headscale_peer_watchdog.sh` on the watchdog host to
   include the `JUMPBOX_TAILNET_STAFF_IPS` nodes in its check.

#### Changed behavior

- `/create` returns HTTP 409 instead of 200 for a missing VLAN pair. The
  portal pages handle both. Update callers that check only the status code.
- `DELETE /koth/api/games/<id>` returns HTTP 409 with the reason if cleanup
  is not complete (`cleanup-vms`). Creating a game leaves such ended games
  intact and refuses their VLANs. KOTH history is not kept for deleted games.

## [2.0.0-rc.1] - 2026-12-11

### Added

#### VPN and cloud access

- `VPN_MODE=headscale` is the default. Use `external` for another VPN,
  for example AWS Client VPN or a site-to-site VPN. The dashboard shows
  `VPN_NAME`, `VPN_INSTRUCTIONS_URL` and/or plain-text `VPN_INSTRUCTIONS`,
  not a Headscale key. Use `none` for a network already routed to the labs.
  It shows no VPN instructions. Labs stay private in all modes.
  See `docs/CLOUD_BACKENDS.md`, "Using another VPN" and "No VPN (internal network)".
- `AWS_CLIENT_CIDRS` sets the client networks that AWS lab security groups
  admit. It defaults to `100.64.0.0/10` and is required outside Headscale mode.
  Startup and preflight refuse `0.0.0.0/0`, a prefix shorter than `/8`,
  overlapping entries, more than eight entries or overlap with `AWS_LAB_CIDR`.
  To change it on a live site, stop and recreate every portal process.
- Leave `AWS_ROUTER_INSTANCE_ID` or `GCP_ROUTER_INSTANCE` empty to run that
  cloud without a router. Deployments do not start or wait for one, and
  the idle-stop job skips that backend.
- `scripts/preflight_env.py --summary` shows the VPN mode and each enabled
  backend's router and allowed client networks. Output without the flag
  does not change. The release bundle includes `app/backends/network_slots.py`
  for the client-network checks.

#### Proxmox and jumpbox

- `scripts/sync_template.sh` accepts an optional fifth argument for the
  replica's target VMID, from 8500 to 8999.
- `LAB_BRIDGE` (default `vmbr0`) and `VMID_RANGE` (unset keeps the existing
  allocation) isolate staging deployments. See `docs/STAGING.md` for the
  permanent staging stack and two-client acceptance test.
- `scripts/audit_vlan_pairs.py` checks exported VLAN pairs.
- `scripts/apply_headscale_policy.sh --preflight` makes no changes and
  does not contact Headscale. On Proxmox it requires `JUMPBOX_SSH`, working
  SSH and Running Tailscale. `scripts/term_changeover.sh --apply` runs it
  before stage 1 and stops on failure.
- On Proxmox, `scripts/apply_headscale_policy.sh --apply` checks jumpbox peers
  after policy reload with `tailscale status --json` over `JUMPBOX_SSH`.
  `JUMPBOX_PEER_WAIT` defaults to 60 seconds. If peers are missing, it
  restarts Headscale once and checks again. It stops and names any peers
  still missing. Without Proxmox it reports that it skipped the check;
  `JUMPBOX_SSH` is not needed. An empty `enabled_backends` export is refused.
- `scripts/headscale_peer_watchdog.sh` runs the peer check every five minutes
  from a systemd timer, without writing policy. If Tailscale is Running but
  roster peers are missing, it restarts Headscale once. It waits at least
  `HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL` (default 1800 seconds) between
  restarts unless a healthy run intervenes. It reports failure if the
  restart does not help or Tailscale is down. See `docs/JUMPBOX.md`,
  "Headscale peer watchdog".
- `jumpbox_configure.sh` gives dnsmasq `LimitNOFILE=65536` in
  `/etc/systemd/system/dnsmasq.service.d/60-jumpbox-limits.conf`. The default
  limit of 1024 was too low for the full 401 VLANs.
- Every `jumpbox_configure.sh --apply` installs `inet jumpbox_lab_egress`
  via `jumpbox-lab-egress.service`. Lab VLANs can forward only to `tailscale0`.
  The table counts and drops traffic to the management NIC and other
  interfaces. `--apply` refuses without `nft`. The service enables IP
  forwarding only after loading the table; the sysctl file no longer does it.

#### Staff-only labs

- Set `admin_only: true` and `group_mode: true` to let only admins deploy
  a lab onto a named student group. Students cannot see it on the launch
  page and get 403 from `/create`. Group members see it read-only on their
  dashboard. Only admins can Extend or Destroy.
- `vm_records.staff_managed` keeps that protection after a catalog rename
  or removal, or after you clear `admin_only`. The lab does not use the
  group's own lab slot. An admin cannot run a second live copy on the same group.
- The catalog refuses a non-boolean `admin_only`, use without `group_mode`,
  use with `koth_mode`, `/` in a staff-only lab's display name, or machine
  names shared with another group-mode lab. A KOTH game never uses a
  staff-only deployment group.

### Changed

#### VLAN layout

- The jumpbox serves each student's internal VLAN. Its default tags are
  200–299 with subnets `10.<N-100>.1.0/24`. The entry band ends at 199.
  Headscale grants each student their own internal VLAN on every enabled backend.
- `VLAN_BANDS` sets the student pools and pair offset, group pools and
  roster cap (the entry-band size). The seed, importers,
  `scripts/term_changeover.sh`, `scripts/audit_vlan_pairs.py`,
  `scripts/migrate_add_vlan.py`, network-slot export, Headscale and jumpbox
  use this layout. The export key is `config.vlan_bands`, not
  `jumpbox_vlan_bands`. The group entry pool stops at 399 by default, not
  400. If the student pool cannot fit all pairs, `migrate_add_vlan.py`
  refuses before it assigns any.
- The portal refuses an invalid layout: missing or repeated `entry`,
  `internal`, `group-entry` or `group-internal` bands; overlaps; unequal
  student band sizes; a group-internal band smaller than group-entry;
  tags outside 2–4094; invalid addresses; or, with AWS or GCP enabled,
  tags above 500. `scripts/preflight_env.py` applies the same layout rules
  and reports old settings in `.env`. It cannot check stored pairs.
- Startup refuses a user or whitelist pair outside the student bands. If
  any student pair exists, startup also refuses a missing or different
  `vlan_layout_record`, even if all tags still fit. A change in offset can
  move a subnet without changing its tag. The error shows both layouts if
  they differ. With no stored pair, the portal records its layout at first
  start. An explicit group or KOTH VLAN outside every band still starts
  with a warning.
- `scripts/accept_vlan_layout.py` lists changed student networks by default.
  `--apply` checks live VMs and deployment admission before it records a
  new layout. After acceptance, a process still on the old layout refuses
  new deployments with `restart required`.
- On Proxmox, `scripts/apply_headscale_policy.sh` refuses every mode if the
  export's layout differs from `VLAN_BANDS` in `scripts/site.env` or the
  default. The operator checkout and the portal must agree.
- The tailnet range `100.64.0.0/10` is reserved for lab CIDR validation
  only in Headscale mode. Other modes no longer return `headscale_key` from
  `/auth/me` or other user responses.

#### Internal network access

- On Proxmox, the VPN grants a group or KOTH player only their entry
  network. To reach an internal network, go through a host on the entry
  network. The policy refuses a base rule that opens a protected network to
  a roster device. Individual entry and internal access does not change.
  AWS, GCP and external VPNs do not enforce this restriction; cloud grants
  and router advertisements do not change.
- The jumpbox advertises one `/24` per VLAN, not `10.0.0.0/8`. The
  aggregate could override a client's route through its entry host.
  `jumpbox_configure.sh --isolate-vlans` (J2) and `--allow-vlans` now
  control only VLAN-to-VLAN forwarding. Lab egress does not wait for J2.
- Lab egress drops traffic in both directions between `tailscale0` and
  internal VLANs of groups and non-ended KOTH games. Only
  `JUMPBOX_TAILNET_STAFF_IPS` is exempt. Use single addresses of live
  non-roster nodes, such as staff devices and the portal host.
- Proxmox group and KOTH deployments need their internal VLAN in
  `protected_vlans` (`scripts/record_protected_vlans.py`). The portal
  never reuses a recorded tag as an entry VLAN or student internal VLAN.
- While any VLAN is protected, applying policy requires a loaded staff-only
  SSH filter that admits no roster device and a jumpbox with no proxy-capable
  listener. `jumpbox_configure.sh` refuses without
  `/etc/jumpbox/tailnet-protection.json`.

#### Deployment access and cleanup

- `/list` and `/api/vms` show a group's labs only to current members.
  `/api/vms/<id>`, Extend and Destroy already refused former members.
  Extend and Destroy now recheck access after the lifecycle lock, including
  disabled accounts, demoted admins and students who changed groups.
- `/create` checks available slots and duplicates after the deploy lock.
  If the student's group changed while they waited, it returns 409:
  `Your group changed; reload and try again`.
- `/create` returns 409 without changes if another lab claims a machine
  name, including in a failed-deploy survivor file:
  `Another lab already uses the machine name ...; nothing was changed`.
  It returns 503 without changes if it cannot read the inventory or the
  survivor files.
- Cleanup checks ownership again just before destroying a guest. A failed
  deploy removes only its own guests or guests no record or survivor entry
  claims. It never rewrites another deployment's record.

### Documentation

- The README and runbooks cover SIS User ID at registration, a test pair
  inside `VLAN_BANDS` for local testing, the three supported backends
  (`proxmox`, `aws`, `gcp`), VPN modes, recorded layouts, KOTH claim modes,
  protected networks, student groups and using a release tag rather than `main`.
  Superseded refactoring, authentication-implementation and deployment-group
  notes were removed.

### Removed

- The unreleased image builder `scripts/image_build/` moved to
  [lab-image-builder](https://github.com/Ragnar-Security/lab-image-builder).
- The portal warns about and ignores `JUMPBOX_VLAN_BANDS`,
  `GROUP_ENTRY_VLAN_MIN`, `GROUP_ENTRY_VLAN_MAX`, `GROUP_INTERNAL_VLAN_MIN`
  and `GROUP_INTERNAL_VLAN_MAX`. Use `VLAN_BANDS`.
- `.env.example` no longer lists unused settings: `PROXMOX_PORT`, `APP_PORT`,
  `MIN_FREE_MEMORY_GB`, `ADMIN_FULL_NAME`, `ADMIN_EMAIL` and `ADMIN_STUDENT_NAME`.

### Fixed

#### Dashboard and KOTH

- Dark-theme cards use the theme's text color. VPN setup instructions
  are readable.
- Scoreboard streams check their session on staggered intervals instead of
  every frame. `KOTH_STREAM_REVALIDATE_SEC` (default 60 seconds) is the
  longest a stream remains open after logout, password change, account
  disablement or deletion, or when its game is no longer active.
- Both the end button and timer publish `game_ended` before VM teardown.
  The stream delivers the event and closes. The browser reconnects to
  follow the next game. The end button's response still includes
  `destroyed_vms`; the event no longer includes it.
- On MySQL, the unique key on `koth_flag_submissions` uses the generated
  `accepted_singleton` column. A wrong guess no longer blocks the flag for
  that team or returns 500 on a second wrong guess.
- All shipped Compose files pass `KOTH_*` settings, including
  `KOTH_DEFAULT_SCAN_INTERVAL_SEC`. Unset values keep their defaults.

### Upgrade notes

Upgrade from 1.1.0 only at term changeover. Use release-matched scripts and
the rc.2 and rc.3 corrections. Follow `docs/INTERNAL_VLAN_ROLLOUT.md` (schema
steps in section 2), `docs/JUMPBOX.md` and `docs/TERM_CHANGEOVER.md`.
`docs/PRODUCTION_DEPLOYMENT.md`, step 3, has the same schema commands.
Stop at the first failure.

#### Before you upgrade

1. **Preconditions.**
   1. Record the old `JUMPBOX_VLAN_BANDS` from `.env`, or its default:

      ```text
      entry:100-200:0:0 group-entry:300-399:200:2 group-internal:400-500:300:4
      ```

      Do not use the old value under the new name. Add an `internal` band
      the same size as `entry`, without overlaps. Use `group-entry` and
      `group-internal` for custom group pools. The new default is:

      ```text
      entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4
      ```

   2. Set `NEW_VLAN_BANDS=` to the new layout. Audit the pairs from the new
      checkout with the `--bands` support described in rc.2. The 1.1.0 export
      has no layout.

      ```bash
      docker exec <PORTAL_APP_CONTAINER> python scripts/export_network_slots.py | python3 scripts/audit_vlan_pairs.py --bands "$NEW_VLAN_BANDS" -
      ```

      It must print `ok`. Fix any offending rows first. On Proxmox, set
      `JUMPBOX_SSH` in `scripts/site.env`. Check that you can use it to run
      `tailscale status --json` from the operator machine.
   3. In `.env` and `scripts/site.env`, remove `JUMPBOX_VLAN_BANDS`,
      `GROUP_ENTRY_VLAN_*` and `GROUP_INTERNAL_VLAN_*`. Set the same
      `VLAN_BANDS` in both or use the default. Leave `LAB_BRIDGE` and
      `VMID_RANGE` unset in production. `docker-compose.yml` and
      `docker-compose.prod.yml` pass `VLAN_BANDS`. Replace the old variable
      in custom Compose files. For new VPN modes, pass `VPN_MODE`,
      `VPN_NAME`, `VPN_INSTRUCTIONS_URL`, `VPN_INSTRUCTIONS` and
      `AWS_CLIENT_CIDRS`. Existing Headscale and router configurations
      and default AWS security groups do not need changes.
   4. On Proxmox, move student-facing group and KOTH hosts to the entry
      network if they are on the internal network. Announce a maintenance
      window. Pause player access, end running KOTH games and destroy
      group deployments. Keep access closed until you verify isolation.
2. **Deploy the portal** in this order:
   1. Use the site's Compose stack. For a production build from a checkout
      without `COMPOSE_FILE` in `.env`, first run
      `export COMPOSE_FILE=docker-compose.prod.yml`. Run
      `docker compose build vm-automation` or, for a released image,
      `docker compose pull vm-automation`. Stop the old portal:
      `docker compose stop vm-automation`.
   2. Run all schema migrations from the new image. First run
      `scripts/migrate_koth_flag_submission_index.py --check` to see the row
      count and proposed change. Schedule the migration between games. It
      exits 2 on an active game unless you pass `--during-game`. Reads
      continue but flag submissions wait (`ALGORITHM=COPY, LOCK=SHARED`).
      On MySQL 8.0, measured times were 0.3 s for 2,000 rows, 0.6 s for
      20,000, 2.3 s for 200,000 and 17 s for 1,000,000. It repairs a table
      from `db.create_all()` and skips one from `migrate_add_koth.py`.

      ```bash
      (
        set -e
        for migration in migrate_koth_claim_mode.py migrate_add_session_version.py \
                         migrate_vm_deletion_retry.py migrate_add_password_reset_tokens.py \
                         migrate_add_coordination_tables.py migrate_add_alert_outbox.py \
                         migrate_add_vm_backend.py migrate_add_protected_vlans.py \
                         migrate_koth_flag_submission_index.py migrate_add_staff_managed.py; do
          docker compose run --rm -T vm-automation python scripts/$migration
        done
        echo "migrations: ok"
      )
      ```

      Go on only after `migrations: ok`. Check the unique key for
      `accepted_singleton` with `SHOW CREATE TABLE koth_flag_submissions`.
      The staff migration adds `vm_records.staff_managed` (`BOOLEAN NOT NULL DEFAULT FALSE`).
      Existing deployments stay ordinary labs.
   3. Seed the layout record with the old layout. Then dry-run acceptance:

      ```bash
      docker compose run --rm -T vm-automation \
        python scripts/migrate_add_vlan_layout_record.py --bands '<pre-upgrade layout>' \
        && docker compose run --rm -T vm-automation python scripts/accept_vlan_layout.py
      ```

      With no stored pairs, skip the seed, not the dry run. To seed from
      a copy of the old file, use `--site-env <path>`. It reads `VLAN_BANDS`,
      then `JUMPBOX_VLAN_BANDS`, then the old default. The seed validates
      every stored pair. The dry run exits nonzero if blocked. If it lists
      a changed entry network, stop and fix the new layout.
   4. Run `docker compose run --rm -T vm-automation python scripts/accept_vlan_layout.py --apply`.
      Stored tags do not change. Run `docker compose up -d`.
   5. With the new portal running, run `scripts/apply_headscale_policy.sh --preflight`.
      It cannot pass against the old portal (see rc.3). Wait for
      `preflight passed` before jumpbox adoption or changeover.

#### After you upgrade

3. **Adopt the jumpbox.** Remove `JUMPBOX_TS_ROUTES` from `jumpbox/site.env` or
   `SITE_ENV_FILE`, from `scripts/site.env` and from the invoking shell.
   `jumpbox_configure.sh` refuses if it still sees this setting or
   `JUMPBOX_VLAN_BANDS`. Adopt a hand-built jumpbox first (`docs/JUMPBOX.md`).
   Run `jumpbox_configure.sh --apply`, then
   `jumpbox_configure.sh --apply --ssh-staff-only`. The egress table removes
   management and internet access from lab VMs. Install packages in the
   image instead. Check that a lab VM's ping to the management gateway
   increments the drop counter, that its SSH fails and that staff SSH works.
4. For group and KOTH protection, set `JUMPBOX_SSH_STAFF_IPS` without
   student devices. Remove student logins and proxy services from the jumpbox.
   In `scripts/site.env`, set `JUMPBOX_TAILNET_STAFF_IPS` to staff addresses
   that need internal access. Include the portal host's tailnet address for
   KOTH; give its tailnet user `group:staff` as in rc.2. Give `JUMPBOX_SSH`
   passwordless `sudo`. If the jumpbox is untagged, use `headscale nodes tag`
   with the verified node ID. Do not leave the tailnet. If you must
   re-enroll it, drain individual labs too: their VPN routes go down until
   the jumpbox serves them again.
5. Set `internal_nic: false` on each single-machine individual entry point.
   Run `scripts/term_changeover.sh --apply`. It runs preflight and four
   stages. Stage 4 reapplies policy and on Proxmox must report
   `verified: the jumpbox lists every roster device as a peer.`
   Install the Headscale peer watchdog timer. After any jumpbox reboot or
   Tailscale restart, run `scripts/apply_headscale_policy.sh --apply` to
   check peers. On Headscale 0.27.1 a reconnect can leave students without
   lab access until Headscale restarts.
6. Apply protection once the incoming term's groups exist. Reapply when
   you add a group or game (see rc.3). Run `scripts/apply_headscale_policy.sh`
   as a dry run, then with `--apply`. It derives the protected VLANs and
   checks the exemptions and jumpbox. It installs
   `/etc/jumpbox/tailnet-protection.json` and the egress unit and table.
   It verifies the loaded table before installing, reloading and verifying
   the Headscale policy and peers. Only then does it record the protected
   VLANs in the portal. Any failure stops the remaining steps.
7. On every Proxmox router, advertise the `/24`s alongside the aggregate
   before withdrawing it. On the jumpbox:

   ```bash
   sudo tailscale set --advertise-routes="10.0.0.0/8,$(python3 jumpbox/jumpbox_netgen.py routes --bands "$VLAN_BANDS")"
   headscale nodes approve-routes --identifier <id> --routes "10.0.0.0/8,<the same list>"
   headscale nodes list-routes
   ```

   Skip approval when `autoApprovers` covers the routes. Verify that every
   `/24` is served. Then run `sudo jumpbox/jumpbox_configure.sh --apply --tailscale`
   to advertise only the `/24`s. For an unmanaged jumpbox, use the same
   `tailscale set` with the list alone. Without `autoApprovers`, run
   `headscale nodes approve-routes --identifier <id> --routes "<the list>"`.
8. Before reopening, check that an individual student reaches their entry
   and internal networks. Check that a group member and a KOTH player reach
   the entry network but can reach internal hosts only through an entry host.
   Check that listed staff reach internal hosts and that the portal's KOTH
   probes see every box (`docs/STAGING.md`, section 7). Then reopen.
9. Enable J2 only after the log-only J1 check is accepted: at least seven
   days with every cross-VLAN flow accounted for. Use the agreed KOTH list:
   `jumpbox_configure.sh --apply --no-try --isolate-vlans [--allow-vlans <list>]`.
   Enable two-machine AD labs only after J2 is live and checks show that
   students cannot reach other students' networks.

#### Changed behavior

- `scripts/build_students_merged.py` requires `--site-env <path>` or
  `--bands <VLAN_BANDS>`. The changeover passes the layout it loaded.
- Change the layout between terms with `scripts/accept_vlan_layout.py`
  (dry run, then `--apply`), or set `VLAN_BANDS` back to the recorded
  layout. See `docs/JUMPBOX.md`, "Address plan".
- A catalog without `admin_only` works as before. Proxmox group and KOTH
  internal networks, unlike individual networks, now require an entry host
  for student VPN access.

#### Rollback

See `docs/INTERNAL_VLAN_ROLLOUT.md`, section 8, especially "Decide first"
and item 5. Fixing forward may preserve students' newly enrolled devices,
deployments and access. If you roll back, pause player access.

1. Re-advertise `10.0.0.0/8` alongside the `/24`s. Approve the aggregate
   before withdrawing the `/24`s. Reapply the previous Headscale policy with
   the previous release's `apply_headscale_policy.sh`.
2. Put `{"vlans": [], "staff_ips": []}` in the protection file. Run
   `jumpbox_configure.sh --apply` or reload the table from that file. This
   keeps the egress table but removes the internal tailnet drops.
3. Before starting 1.1.0, have an admin destroy every staff-managed lab.
   `SELECT vmid FROM vm_records WHERE staff_managed AND NOT destroyed`
   must return no rows. Check `UNTRACKED_SURVIVORS_FILE` (under `data/` by
   default) and its `.importing` counterpart for `"staff_managed": true`.
   Let the new portal import each such guest on startup or an expiry pass
   once the database is back, then destroy it. Alternatively, destroy the
   guest by hand and remove its entry. 1.1.0 ignores that field and
   `admin_only`, so it would expose these labs and let group members
   destroy them. Switch to a `templates.yaml` with no `admin_only` groups.
4. Stop the portal for the switch. Keep the migrated database and `data/`.
   1.1.0 ignores `protected_vlans` and reads the migrated schema and files.
   Restore the pre-upgrade backup only if a migration failed and nothing
   has been written since. In `.env` and `scripts/site.env`, replace
   `VLAN_BANDS` with the recorded pre-upgrade `JUMPBOX_VLAN_BANDS`.
5. If the jumpbox was tagged or re-enrolled after the Headscale backup,
   match its identity and tag to the restored database. Verify individual
   access before reopening. Keep group and KOTH access closed until the
   active policy and firewall enforce isolation.

## [1.1.0] - 2026-11-14

### Added

#### Cloud labs

- `ENABLED_BACKENDS` adds Amazon EC2 and Google Compute Engine alongside
  Proxmox. Set `backend:` on the deployment group or machine and put the
  machine settings in an `aws:` or `gcp:` block.
- Cloud resources carry `LAB_SITE_ID`. `AWS_MAX_VMS` and `GCP_MAX_VMS` cap
  VM counts. VMs have no public IP or direct public TCP/UDP route. Block the
  provider's DNS separately. Each deployment has its own security groups or
  firewall rules. Each cloud starts one subnet router on demand and stops
  it when idle. See `docs/CLOUD_BACKENDS.md`.
- The orphan reaper checks Proxmox and enabled clouds. It deletes only
  resources it can confirm are unowned.
- Use `LIVE_AWS=1` or `LIVE_GCP=1` for real cloud checks (`tests/live/README.md`).

#### Lab networks

- `scripts/apply_headscale_policy.sh` is a dry run by default. It gives
  roster users only their own and their groups' networks and non-ended KOTH
  arenas on each backend.
- `jumpbox_configure.sh --isolate-vlans [--allow-vlans LIST]` blocks routed
  traffic between lab VLANs (`docs/JUMPBOX.md`).

### Changed

- `vm_records` stores `backend`, `provider_id`, `deployment_id` and
  `network_slot`. VM operations use the recorded backend.
- Only sites with `proxmox` enabled need Proxmox settings.
  `docker-compose.prod.yml` passes backend settings to the app. An empty
  value behaves as unset.

### Fixed

#### Changeover

- `jumpbox_configure.sh` works on Ubuntu 24.04 with Python 3.12.3.
  `jumpbox_netgen.py` accepts options between the command and file arguments.
- `term_changeover.sh` and `apply_headscale_policy.sh` use exported
  `HEADSCALE_BASE_POLICY` and `HEADSCALE_POLICY_FILE` values before values
  from `scripts/site.env`.
- `term_changeover.sh` reports `backup: <path>` for replaced files, database
  backups and MySQL dumps. New files get `absent-before: <path>`.
  `undo_file` restores or deletes each file (`docs/TERM_CHANGEOVER.md`,
  "Rollback", and `docs/INTERNAL_VLAN_ROLLOUT.md`, Procedure R).

#### VM cleanup

- For about 10 seconds after cloning, Proxmox can list an empty or stale
  name. If only the name differs, cleanup uses the guest's own config.
  It refuses if that config names another guest.
- Proxmox destroy rechecks identity after stop and before delete. The reaper
  checks before stop too. It leaves reused VMIDs alone and counts a guest
  already gone as destroyed.
- The idle router job logs a stop only when it issues one.

### Upgrade notes

#### Before you upgrade

1. Run `scripts/backup-database.sh`. Record the running commit or image for rollback.
2. Before starting 1.1.0, run the idempotent migrations. The new
   `migrate_add_vm_backend.py` adds the four columns and an index.
   Existing VM records become `backend='proxmox'`. The v1.0.0 image lacks
   the new script. Copy the scripts from the new checkout into the
   running container and run them there. They need only SQLAlchemy.
   Use plain `docker compose` when `.env` sets `COMPOSE_FILE`.

   ```bash
   for migration in migrate_koth_claim_mode.py migrate_add_session_version.py \
                    migrate_vm_deletion_retry.py migrate_add_password_reset_tokens.py \
                    migrate_add_coordination_tables.py migrate_add_alert_outbox.py \
                    migrate_add_vm_backend.py; do
     docker cp scripts/$migration proxmox-vm-automation-prod:/tmp/$migration
     docker compose exec -T vm-automation python /tmp/$migration
     docker compose exec -T -u root vm-automation rm -f /tmp/$migration
   done
   ```

3. For a Proxmox-only site, leave `ENABLED_BACKENDS` unset or set it to
   `proxmox`. The new common settings are `ENABLED_BACKENDS`, `LAB_SITE_ID`
   and `JUMPBOX_VLAN_BANDS` (defaults to the jumpbox's bands). Use only the
   settings for clouds you enable (`.env.example`):
   - AWS: `AWS_REGION`, `AWS_AVAILABILITY_ZONE`, `AWS_LAB_VPC_ID`,
     `AWS_LAB_CIDR`, `AWS_ROUTER_INSTANCE_ID`, `AWS_MAX_VMS`,
     `AWS_ROUTER_IDLE_MINUTES`, `AWS_LAUNCH_TIMEOUT_SECONDS`,
     `AWS_TERMINATE_TIMEOUT_SECONDS`.
   - GCP: `GCP_PROJECT`, `GCP_REGION`, `GCP_ZONE`, `GCP_NETWORK`, `GCP_LAB_CIDR`,
     `GCP_ROUTER_INSTANCE`, `GCP_MAX_VMS`, `GCP_ROUTER_IDLE_MINUTES`,
     `GCP_OPERATION_TIMEOUT_SECONDS`.
4. If enabling a cloud, create the VPC, router and IAM. Increase the vCPU
   quota before the first class. Use complete lab images and block the
   cloud DNS path before students get access. Provide credentials through
   an instance role or untracked Compose override, never a tracked file.
   See `docs/CLOUD_BACKENDS.md`.
5. Keep one gunicorn worker.

#### After you upgrade

1. Before running `scripts/apply_headscale_policy.sh --apply`, move any
   needed access from the blanket `autogroup:member` rule into explicit
   rules in `config/headscale-acl.json`. The apply keeps only the
   `autogroup:self` part of that rule, including for Proxmox students.
   Other base rules with `autogroup:member` or `*` in `src` must grant only
   `autogroup:self`, or the render refuses.
2. Run the policy apply and jumpbox `--isolate-vlans` separately from the
   portal upgrade.

#### Changed behavior

- Proxmox nodes named `aws` or `gcp` are not supported. Startup refuses
  a `FIXED_NODE` with either name. The portal never places a VM there.
- When the Proxmox API is down, `/extend` saves the new expiry and returns
  `success: true` with `extended_count: 0`. The guest's `Expires:` line
  stays unchanged until an extend reaches Proxmox. The reaper leaves the
  guest alone while its record exists.
- When the Proxmox API is down, `/list` shows "state unknown, listing
  unverified" for each VM instead of failing the request.

#### Rollback

Roll back to v1.0.0 without restoring the database only if no cloud records
or cloud survivor entries remain. v1.0.0 treats cloud records as Proxmox and
cannot destroy those guests. It sets cloud lines in
`data/untracked-survivors.jsonl` or its `.importing` counterpart aside as
corrupt. Tear down the clouds and drain the survivor files on 1.1.0.
Run both checks in the rollback step of `docs/PRODUCTION_DEPLOYMENT.md`.
See `docs/CLOUD_BACKENDS.md`, "Teardown and incident response".

## [1.0.0] - 2026-10-27

The first public release. Earlier builds were unversioned and did not
report a version in `/auth/health`.

### Added

#### Release and configuration

- Apache-2.0 license, `NOTICE`, `SECURITY.md` and secret scanning. Keep
  domains, hosts, staff, catalogs and branding in untracked files based on
  `.env.example`, `templates.example.yaml`, `scripts/site.env.example`
  and `config/headscale-acl.example.json`.
- `/auth/health` reports `version` and the `revision` of a release image.
- GHCR has versioned images with provenance and SBOM attestations. Each
  GitHub Release has a deploy bundle (`docs/RELEASING.md`).

#### Accounts and lab operations

- Admins can issue single-use password reset links. A student can have only
  one live link. `SEED_ADMIN_ACCOUNT` controls the generic admin account.
- The database tracks node memory and VMID reservations, the VMID high-water
  mark and password reset limits (`app/coordination.py`).
- `alert_outbox` queues deletion failures and reaped orphans with their
  database changes. Expiry sends the alerts and retries failures with backoff.
- If the database is down, failed deploys record surviving guests in `data/`.
  Once the database is back, expiry can remove them. Expiry retires records
  for guests removed by hand after it confirms their absence in fresh inventory.
- `jumpbox_provision.sh`, `jumpbox_configure.sh` and `jumpbox_accounts.sh`
  rebuild the lab router with VLAN gateways, DHCP, optional Tailscale,
  SSH-key-only login, monitoring and optional staff-only SSH.
  See `docs/JUMPBOX.md`.
- `scripts/rotate_headscale_keys.sh` rotates pre-auth keys.
  `scripts/term_changeover.sh` runs term changeover.

### Changed

- Images install the pins in `uv.lock` and verify their hashes. Gunicorn is 23.0.0.
- The orphan reaper runs after expiry with time and guest limits per pass.
  Alert delivery has its own limits.
- `/extend` and `/destroy` use `deployment_scope` to select one deployment
  instead of every deployment of the same name.

### Fixed

- Expiry does not destroy a guest whose extension committed during its
  expiry check.
- The reaper does not report a failure when the guest is already gone.
  Proxmox reports a missing guest with HTTP 500, not 404.

### Security

- Logout revokes every copy of the session (`users.session_version`).
- Production refuses a seeded admin password shorter than 16 characters.
- MySQL publishes only on loopback.

### Upgrade notes

These steps apply to an unversioned deployment. For an older repository
checkout, first follow "Migrating an existing checkout to this repository"
in `docs/PRODUCTION_DEPLOYMENT.md`.

#### Before you upgrade

1. Run `scripts/backup-database.sh`. Record the running commit or image for rollback.
2. Run all six migrations before starting the new code. They are idempotent
   and only add columns, an index or tables. The old code still runs.
   `db.create_all()` cannot replace the migrations. Copy any missing
   migration into the running image (see `docs/PRODUCTION_DEPLOYMENT.md`,
   "Redeploy an Existing Production Host").

   ```bash
   for migration in migrate_koth_claim_mode.py migrate_add_session_version.py \
                    migrate_vm_deletion_retry.py migrate_add_password_reset_tokens.py \
                    migrate_add_coordination_tables.py migrate_add_alert_outbox.py; do
     docker compose -f docker-compose.prod.yml exec -T -w /app vm-automation \
       python scripts/$migration
   done
   ```

3. Set optional values in `.env` only to change their defaults:
   - `ORPHAN_REAPER_MAX_PASS_SECONDS` (`120`) and
     `ORPHAN_REAPER_MAX_PASS_GUESTS` (`10`) limit each reaper pass.
   - `ALERT_DISPATCH_MAX_PASS_SECONDS` (`20`) and
     `ALERT_DISPATCH_MAX_PASS_ALERTS` (`50`) limit each alert delivery pass.
   - `UNTRACKED_SURVIVORS_FILE` (`data/untracked-survivors.jsonl`) must
     stay on the persistent `data/` mount.
   - `DISTRIBUTED_VM_LOCKS` (`false`) uses MySQL `GET_LOCK` when enabled.
     Keep it false with one gunicorn worker.
4. Keep one worker in `gunicorn.conf.py`. The scheduler, live scoreboard,
   reaper schedule and alert delivery still run per process.
5. Update scripts that call `POST /destroy` or `POST /extend` to send
   `deployment_scope=individual` or `deployment_scope=group`.

#### After you upgrade

1. If Extend or Destroy fails in a browser with old JavaScript, hard-refresh
   with Ctrl+Shift+R (Cmd+Shift+R on macOS). The bundled pages send the field.

#### Changed behavior

- `POST /destroy` and `POST /extend` refuse requests without `deployment_scope`.

#### Rollback

The old code ignores the added columns and tables. No database restore
is needed to run the previous build. That build does not deliver pending
`alert_outbox` alerts or read failed-deploy survivor files. Follow the
rollback step in `docs/PRODUCTION_DEPLOYMENT.md`.

[Unreleased]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0...HEAD
[2.0.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0-rc.3...v2.0.0
[2.0.0-rc.3]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0-rc.2...v2.0.0-rc.3
[2.0.0-rc.2]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0-rc.1...v2.0.0-rc.2
[2.0.0-rc.1]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v1.1.0...v2.0.0-rc.1
[1.1.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/releases/tag/v1.0.0
