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

- A student could deploy a lab the launch page hid from them by posting its
  name to `/create`: a disabled lab (one not yet opened, for example), a lab
  assigned to other students, a KOTH arena's boxes as a personal lab, or a
  group lab while in no group. `/create` now applies the launch page's rule
  and refuses every such lab with 403 "This lab is not available to you.",
  the same answer a student gets for a name that does not exist, so guessing
  a name no longer reveals that a hidden lab exists; the refusal also does
  the same database work either way. Staff-only labs get the same answer
  instead of "This lab is deployed by staff only.". Access is decided again
  after the deploy lock, so a lab assigned to others or disabled while the
  request waited is refused. Anonymous visitors of `/templates` now see only
  the labs a student with no assignments and no group sees. Admins keep
  their access unchanged.
- On MySQL, an assignment row whose name differed from a lab's only in case
  could make that restricted lab look unrestricted to every student.
  Assignment names are now compared exactly.
- `templates.yaml` display names must be unique, ignoring case. A repeated
  name is reported in the admin template listing, and neither group is
  listed or deployed until it is fixed.
- Extend and Destroy matched the submitted lab name as a pattern, so `_` or
  `%` in it, or a different case, could select another lab of the student's.
  They now act only on the deployment whose name matches exactly, take the
  extension length from that deployment's own lab, and never act on a KoTH
  machine for a student.
- The KoTH player page no longer receives the arena's deployment group name.
- The term changeover now expires the pre-auth keys it replaces. Once the
  portal holds the new roster, `scripts/term_changeover.sh --apply` expires
  every key that was live before the run and is not the key the roster now
  carries, and a dry run reports how many it would expire. Before, each kept
  student's previous key stayed valid until `KEY_DAYS` ran out.
  A key is expired only once its user's replacement is live and delivered.
- When only keys change (the same students and SIS IDs), stage 3 puts the
  new keys into the existing accounts in one transaction instead of purging
  accounts, VM records, assignments and King of the Hill history; the purge
  is kept for a changed set of students. Before the database changes, the
  changeover checks that the app container can read the delivered roster.
- Before asking Headscale for each key, the Headscale helper journals the
  user's existing key IDs (never key values). A failed run expires every key
  it made, including one whose reply never arrived; a run that died leaves
  the journal, and the next `--apply` expires those keys before creating any.
- Stage 1 compares the key file with the keys Headscale still accepts, not
  just with their presence: a key Headscale reports expired or unknown is
  reissued. A Headscale listing of an unexpected shape, or none, stops the
  run without printing it.
- Key rotation now also replaces the Headscale host's `students_with_keys.csv`
  (backed up, staged owner-only, renamed), so a changeover after a rotation
  no longer reseeds the portal with expired keys. Rotation, the changeover,
  the Headscale helper and the changeover's policy stage share the
  `.rotate.lock` lock on both hosts and check it before each change; the
  helper run by hand takes it itself. Breaking a stale lock is now atomic.
- The changeover refuses, before anything changes, an export that lists
  `HEADSCALE_KEEP_USER` or a `HEADSCALE_STAFF` login, so those identities
  never get a student key, or a login with characters other than letters,
  digits, `.`, `_` and `-`; the helper and the merge tool refuse them too.
- The Headscale host refuses to run the helper from memory files it cannot
  seal.
- Every stage reads one private snapshot of the Canvas export, whose SHA-256
  the Headscale host checks before the helper reads it. The helper and the
  merge tool read the export by the same rules (a row without a SIS User ID
  is dropped by both; a repeated login is refused by both), and the dry-run
  check compares the full sets of users to remove and create, not only a
  count.
- The roster purge runs as one transaction, and the pre-purge dump must end
  with mysqldump's `-- Dump completed` trailer (it now passes
  `--no-tablespaces`).
- Key rotation never prints Headscale's output from a failed key creation
  (it could carry the new key), reports a failed expiry by key ID, delivers
  the portal roster through a remote `mktemp` file whose hash is checked
  before the rename, and removes its staging file on failure.
- Both tools remove staging files an interrupted run left, under the lock.
- The portal roster's group is a site setting, `PORTAL_ROSTER_GID` (default
  `1000`), and both tools check the delivered file's owner, group and mode,
  not only that `chgrp` succeeded.
- The changeover requires the Headscale key file to be owned by the SSH
  account and sets its mode to `0600`, even on an otherwise no-op run.
- Every `backup:` line is followed by a reminder that the backup holds live
  keys until `KEY_DAYS` pass; `docs/TERM_CHANGEOVER.md` ("Backup retention")
  gives the prune commands.
- The missing-host-key advice compares the fingerprint read on the host's
  console instead of appending whatever `ssh-keyscan` returns.
- `build_students_merged.py`, the Headscale helper and the changeover print
  counts; `--verbose` names the logins.
- `docs/TERM_CHANGEOVER.md`: the MySQL restore passes the password through
  `MYSQL_PWD`, the restore commands are chained so the first failure stops
  the rest, and the rollback says that a dropped session leaves the result
  unknown, with the checks that tell which steps finished.
- The production database healthcheck passed the MySQL root password to
  `mysqladmin` as a `-p` argument every 10 seconds, where any local user on
  the host could read it from the process table. It now goes through
  `MYSQL_PWD`, expanded inside the container. No shipped Compose file puts a
  password in a process argument.
- `setup-production.sh` regenerated `SECRET_KEY` and both MySQL passwords
  even when the operator chose to keep an existing `.env`, locking the app
  out of an initialized database and ending every session. Keeping `.env`
  now changes none of its values. The script reads `.env` as Compose does,
  so a line inside a multi-line quoted value is never taken for a setting,
  and it rewrites only the assignments it changes. Every answer is collected
  before the file is written, in one atomic step, with values quoted so
  Compose reads them literally. The script asks for a Proxmox API token
  first and accepts a password only as a fallback, with a warning.
- A Proxmox token copied with a trailing line break or space could put the
  token secret into logged error messages and tracebacks. Startup now
  refuses a `PROXMOX_TOKEN_ID` or token `PROXMOX_USER` that Proxmox itself
  would not accept or that holds whitespace or control characters, a
  malformed `PROXMOX_TOKEN_SECRET`, and a token ID without its secret or the
  reverse, naming the setting but never its value. The Proxmox service, the
  orphan reaper and the callers of the cluster inventory redact credentials
  from every error they log, and a failed connection or inventory read
  raises an error that carries no credential and chains no other.
- `scripts/init_db.py` refuses `SEED_TEST_STUDENT=1` in production, before
  it touches the database: that account has a published password.
- `scripts/import_students.py`, `scripts/init_db.py` and
  `scripts/convert_canvas_roster.py` print counts instead of student logins
  and SIS user IDs. The first and last list them with `--verbose`;
  `init_db.py`, which runs at every container start, never does. A database
  error during either import, and a failed rollback after it, is reported
  by class only, without parameters that can hold pre-auth keys.
- `scripts/deploy_auth.sh` makes `.env` owner-only before adding a secret
  to it, and passes the roster to the import on standard input instead of
  leaving a copy in the container.
- `scripts/preflight_env.py` checks the Proxmox token settings, warns when
  `.env` is readable or writable by other users, and reads `.env` as Compose
  does: multi-line quoted values, escapes in double quotes, and `${NAME}`
  references in unquoted and double-quoted values.
- `scripts/jumpbox_accounts.sh create` reads the login from the CSV's one
  `SIS Login ID` column with a CSV parser, and refuses a header row with no
  such column, two of them, or one that differs only in case or spacing. It
  used to take everything after the first comma, so a multi-column roster put
  whole rows, VPN pre-auth keys included, on `useradd` command lines and into
  error output. Every login must match `^[a-z_][a-z0-9_-]{0,31}$`, or the run
  names the bad line numbers and creates nothing. Initial passwords go to a
  new mode-0600 file, opened exclusively and without following a symbolic
  link, in a mode-0700 directory (default `/root/jumpbox-credentials`); that
  directory and every directory above it must be owned by root and writable
  by no one else. Each account is created locked; its password is recorded in
  a private pending journal and set while the account is still locked, and
  only then is the account unlocked and its row written to the credentials
  file. A failed account stays locked and is completed by the next `create`,
  and only one `create` runs at a time.
- `scripts/jumpbox_configure.sh` shows a dry-run diff only for its generated
  files that hold no secret. Any other file, such as the netplan file (which
  can carry Wi-Fi passwords), is reported only as new, changed or changed in
  mode, never with its content. The Tailscale auth key is read only from
  stdin, and its file lives in one fixed root-only directory
  (`jumpbox-ts-authkey/` in `/run`, the snap's common directory or
  `JUMPBOX_TS_KEY_DIR`) under directories only root can write. The file is
  removed when the run exits for any reason (failure, Ctrl-C, a dropped SSH
  session); a run holds the directory's lock for the whole join and first
  removes key files an interrupted run left behind.
- `scripts/apply_headscale_policy.sh` prints a policy summary by default:
  counts of ACL rules added, removed and changed, their positions and the
  other sections that differ, naming no roster login. Its peer check counts
  missing devices instead of naming them. `--verbose` prints the full diff and
  the device names. The policy now streams to the Headscale host over SSH into
  a mode-0600 temporary file that is removed on exit or on a hangup,
  interrupt or termination, and is checked against its SHA-256 before use;
  upload files older than an hour that an interrupted run left are removed.
  The backup is created exclusively and set to mode 0600 before the policy
  is copied in, and only the container's mounts are read from
  `docker inspect`.
- `apply_headscale_policy.sh` and `headscale_peer_watchdog.sh` create their
  temporary files owner-only and keep only the node fields the peer checks
  read, so no key material from `headscale nodes list` reaches a file. The
  watchdog logs how many devices are missing, not their names, unless
  `HEADSCALE_WATCHDOG_VERBOSE=1`.

### Upgrade notes

- `/create` needs no migration or configuration change. Scripts or clients
  that post a hidden lab's name to `/create` for a student now get 403
  instead of a deployment or a "not found" error.
- Check the admin template listing for display names that differ only in
  case; rename one of each pair, moving its assignments first, or neither
  can be deployed.
- Renaming a lab in `templates.yaml` leaves its assignments on the old name
  and the renamed lab unrestricted: assign the students to the new name
  before renaming, then clear the old one.
- Headscale 0.27's `preauthkeys expire` takes the key as an argument, so a
  key being expired is on that one command line inside the Headscale
  container for the length of the call, after it has been replaced. Keys
  are chosen by ID; nothing prints them.
- The first `--apply` changeover after upgrading expires old keys of roster
  users still live from earlier runs or rotations. Run the dry run first; it
  reports the count.
- Check the portal host's group `1000` (`getent group 1000`): it must be a
  dedicated service group, not the first human account's group. Otherwise
  set `PORTAL_ROSTER_GID` in `scripts/site.env` to a dedicated group and add
  it to the `vm-automation` service with `group_add`
  (`docs/TERM_CHANGEOVER.md`, "The roster's group").
- A Canvas export whose SIS Login IDs hold other characters than letters,
  digits, `.`, `_` and `-` is now refused.
- After changing the app container's groups for `PORTAL_ROSTER_GID`,
  recreate the service (`docker compose up -d vm-automation`); a restart
  keeps its old groups.
- Review existing backups under `REMOTE_BACKUP_DIR` and
  `.git/term-changeover-backups/`, and delete those older than `KEY_DAYS`.
- Recreate the database container so it picks up the new healthcheck:
  `docker compose -f docker-compose.prod.yml up -d db`. If nothing on the
  host connects to `127.0.0.1:3306`, consider removing that publish
  (`docs/PRODUCTION_DEPLOYMENT.md`, "Database port").
- With a Proxmox API token, `PROXMOX_TOKEN_ID` must hold the token name only
  (the part after the last `!`), `PROXMOX_USER` the token's owner (any user ID
  Proxmox accepts, `!` included), and
  `PROXMOX_TOKEN_SECRET` the UUID Proxmox generated. Run
  `python3 scripts/preflight_env.py .env` before upgrading; the app refuses
  to start on any problem it reports.
- Remove `SEED_TEST_STUDENT` from a production `.env`. If a test student
  account was ever seeded on live storage, disable it
  (`docs/PRODUCTION_DEPLOYMENT.md`, "First-Time Setup").
- `python scripts/import_students.py` takes `--verbose` to list students,
  and `-` to read the roster from standard input.
- `jumpbox_accounts.sh create` no longer writes `./jumpbox-credentials.csv`.
  Look for the passwords in `/root/jumpbox-credentials/` (or
  `JUMPBOX_CREDENTIALS_DIR`). A `JUMPBOX_CREDENTIALS_FILE` must name a file
  that does not exist yet, in a root-owned mode-0700 directory. Remove the
  `JUMPBOX_CREDENTIALS_FILE=./jumpbox-credentials.csv` line from
  `scripts/site.env` if you copied it from the example.
- `jumpbox_configure.sh` no longer reads `JUMPBOX_TS_AUTHKEY` and refuses to
  run while it is set: pipe the Tailscale auth key to `--authkey-stdin`
  (`docs/JUMPBOX.md`, section 3). Without `JUMPBOX_TS_KEY_DIR` the key file
  now goes to `/run/jumpbox-ts-authkey/` instead of a temporary directory
  (the snap still uses its common directory). A `JUMPBOX_TS_KEY_DIR`, and
  every directory above it, must be owned by root and writable by no one
  else. `flock` (util-linux) is needed to join Headscale.
- Scripts that parsed the unified diff or the missing device names from
  `apply_headscale_policy.sh` or `headscale_policy.py diff` must pass
  `--verbose`. Set `HEADSCALE_WATCHDOG_VERBOSE=1` in `scripts/site.env` for
  the watchdog's journal to name missing devices.

## [2.0.0] - 2026-12-12

The first stable release of 2.0. It contains everything in the 2.0.0-rc.1,
rc.2 and rc.3 sections of `CHANGELOG.md`, plus the fixes below.

### Fixed

- `scripts/term_changeover.sh` ran whatever `headscale_term_changeover.sh`
  an operator had installed in `HEADSCALE_DIR` on the Headscale host, so a
  site that upgraded kept running the old helper and none of its fixes.
  Each call now sends the checkout's own helper and the roster over one SSH
  connection; the Headscale host checks the helper's SHA-256 in memory,
  refuses before anything changes when it differs, and runs it from a
  sealed memory file. No copy of the helper or the roster is ever written
  to the Headscale host's disk, so a hard kill leaves nothing there. Stage
  1 prints the hash it verified.
- The changeover's dry run of a changed roster stopped at stage 2 with "The
  Headscale key file cannot build a complete portal roster", because stage
  1 issues the new keys only under `--apply`. Whenever stage 1 changes
  Headscale (including a term where users only depart), stages 2-4 now
  report that they wait for stage 1's new keys and what they will do, and
  the dry run exits 0 with `Changes pending; run --apply.` A dry run with
  nothing to do still ends with `Changeover complete. Every stage has
  nothing to do.`
- The dry run read a directory, symbolic link or unreadable file at
  `students_with_keys.csv` as a missing key file. It now refuses them, as
  `--apply`'s preflight does.

### Upgrade notes

- **From 1.1.0:** follow the 2.0.0-rc.1 upgrade notes in `CHANGELOG.md`, as
  corrected by the rc.2 and rc.3 notes, then the points in this list.
- **From 2.0.0-rc.1, rc.2 or rc.3:** no schema migration and no new
  setting. Pull the new image and restart the portal. From rc.1 or rc.2,
  also apply the rc.3 notes on the term changeover.
- The Headscale host needs Linux and Python 3.8 or later with
  `os.memfd_create`; without it the changeover refuses before stage 1.
- 2.0.0 no longer uses the copy of `headscale_term_changeover.sh` in
  `HEADSCALE_DIR` on the Headscale host. A 1.1.0 or release-candidate
  checkout still runs it, so keep it until you no longer need to roll back,
  then delete it.
- The `HEADSCALE_SCRIPT` setting is removed. A value left in
  `scripts/site.env` has no effect.

## [2.0.0-rc.3] - 2026-12-12

### Changed

- Publishing a release takes one approval instead of two. The GitHub Release
  job no longer waits for the `release` environment itself: it runs only
  after the approved image and attestation jobs succeed, with nothing but
  the workflow token's `contents: write`.

### Fixed

- `docs/KING_OF_THE_HILL.md` and the README said `docker-compose.prod.yml`
  does not pass the `KOTH_*` settings into the container. Every shipped
  Compose file has passed them since 2.0.0-rc.1; one left unset keeps its
  default.
- `docs/PRODUCTION_DEPLOYMENT.md` and `docs/DEPLOY-FROM-RELEASE.md` said a
  code rollback alone is enough. A rollback from 2.0.0 to 1.1.0 also drains
  the staff-only labs, switches to a catalog without `admin_only` groups,
  keeps the database and `data/`, and restores `JUMPBOX_VLAN_BANDS` in
  `.env` and `scripts/site.env`. Both now point to one procedure,
  `docs/INTERNAL_VLAN_ROLLOUT.md` section 8, item 5, and the 2.0.0-rc.1
  upgrade notes name the `JUMPBOX_VLAN_BANDS` restore.
- The backup archive in `docs/PRODUCTION_DEPLOYMENT.md` left out the
  failed-deploy survivor files, which name guests that may still run with
  no record. It now includes them, and the guide says to leave them in
  `data/` through an upgrade, a rollback and a database restore.
- `docs/INTERNAL_VLAN_ROLLOUT.md` now says that the changeover purges the
  term's groups and KOTH games, so the group and KOTH protection is applied
  after the new term's groups exist and re-applied whenever a group or game
  is created later.
- `docs/INTERNAL_VLAN_ROLLOUT.md` listed `scripts/apply_headscale_policy.sh
  --preflight` among the preconditions checked before the portal upgrade. It
  renders the policy from the portal's export, which a 1.1.0 portal makes
  without `config.vlan_bands`, so it could never pass there. The runbook and
  the upgrade notes now run it after the portal is upgraded, before the
  jumpbox adoption and the changeover.
- `docs/INTERNAL_VLAN_ROLLOUT.md` section 3 expected the lab egress table to
  hold the `tailnet_internal` drops and a `tailnet_staff_v4` set right after
  the jumpbox adoption. That section installs an empty protection, so the
  table then holds only the two vlan rules; the runbook now says so and checks
  the drops and staff sets after the protection apply in section 9.
- `scripts/term_changeover.sh`, `scripts/headscale_term_changeover.sh`,
  `scripts/sync_template.sh` and `setup-production.sh` were committed without
  their executable bit, so running them as the docs show failed with
  "Permission denied", and the changeover's `test -x` on the Headscale helper
  failed on a checkout that kept the mode. They are executable now.
- `scripts/term_changeover.sh --apply` on a fresh checkout, which has no
  `data/` directory, failed in stage 2 after stage 1 had already replaced the
  Headscale keys. Before stage 1 it now creates `data/` (mode 755, as the
  portal's) and the local backup directory (also in a linked worktree, where
  `.git` is a file), creates the portal host's backup directory, and refuses,
  changing nothing, when the portal host has no writable `data/`.
- `scripts/term_changeover.sh --apply` ended with an instruction to put
  `data/students_merged.csv`, which holds live VPN pre-auth keys, into git,
  although the docs require it to stay untracked and the repository is
  public. It now says to keep the file untracked and never commit, push or
  force-add it; students read their key on their dashboard.
- Under a permissive umask, `scripts/term_changeover.sh` wrote the local
  `data/students_merged.csv` (live VPN pre-auth keys) world-readable (0664
  measured), and kept the mode of a roster an older run had left so.
  `scripts/build_students_merged.py` and `scripts/convert_canvas_roster.py`
  did the same. Every roster, key and backup file they write is now created
  0600; the portal's copy stays 0640 with group 1000, which its container
  needs to read it.
- A failed whitelist seed at portal start printed the database driver's
  error, whose bound parameters include the students' pre-auth keys, to the
  container log. The seed now reports only the error class, without chaining
  the driver exception, and the production and development database engines
  hide bound parameters in every error.
- `scripts/headscale_term_changeover.sh --apply` truncated the live
  `students_with_keys.csv` and appended the new keys to it in place, so a
  file another account could write kept its old permissions and received the
  keys, and a failed user or key left a partial file. It now stages the keys
  in a new 0600 file created before any user is removed, stops at the first
  failure with the live file unchanged, and renames the complete file over it.
- `scripts/term_changeover.sh` ran under Git Bash and from a checkout on a
  Windows drive under WSL, where owner-only file modes do not protect the
  VPN keys it writes. It now refuses to start there; the runbook requires a
  Linux filesystem for the operator checkout (a Linux host, or WSL with the
  checkout under the Linux home).
- `scripts/term_changeover.sh` wrote its backups and staging copies to
  names derived from the time, so a file or link someone created there first
  received the roster or the keys, and a failed delivery left the incoming
  roster in a temporary file. Every backup and staging file is now a new
  owner-only file from `mktemp`, staged in a private `data/.changeover/` and
  removed on failure. A roster with the right content but a wider mode is
  replaced instead of reported as done, and the documented rollback writes
  through a new owner-only file instead of reusing a `.restoring` name.
- The changeover's preflight checked only that directories were writable,
  so a symlinked `data/`, a live roster or key file that was a link or
  unreadable, or a portal account unable to give the roster group 1000
  failed only after stage 1 had replaced the Headscale keys. Before stage 1
  it now refuses those, and creates and removes a probe file in every
  staging and backup directory on each host, including a group-1000 probe on
  the portal host.
- `.gitignore` excluded the roster and key files but not the temporary,
  partial and restore copies an interrupted run leaves (`.tmp`, `.restoring`
  and staging files). It now excludes the changeover's `data/.changeover/`
  and every such name the roster tools use, old and new.
- `docs/TERM_CHANGEOVER.md` did not say where the changeover runs from, and
  the deploy bundle does not ship it. The runbook and
  `DEPLOY-FROM-RELEASE.md` now say: on an operator machine, from a git
  checkout of the release tag the portal runs, with the commands.
- `scripts/README.md` gave the VLAN pair audit with bare script names, which
  do not run from the repository root; it now gives the full command the
  runbooks use.

### Upgrade notes

- **From 1.1.0:** follow the 2.0.0-rc.1 upgrade notes below, as corrected
  by 2.0.0-rc.2 and this release: run `scripts/apply_headscale_policy.sh
  --preflight` after the portal upgrade, not before it.
- **From 2.0.0-rc.1 or 2.0.0-rc.2:** no schema migration and no new
  setting. Pull the new image and restart the portal.
- **Term changeover:** run `scripts/term_changeover.sh` on a Linux
  filesystem, from a git checkout of this release tag
  (`docs/TERM_CHANGEOVER.md`). It now refuses to start under Git Bash,
  MSYS or Cygwin, or with its data, backup or temporary directory on a
  Windows-backed filesystem, because owner-only file modes are not enforced
  there. Roster and key files from earlier runs may be world-readable:
  `chmod 600` the local `data/students_merged.csv` and any
  `students_with_keys.csv` on the Headscale host; the next changeover also
  replaces them owner-only.

## [2.0.0-rc.2] - 2026-12-12

### Fixed

- The upgrade's VLAN pair audit could never pass on a 1.1.0 portal: its
  export has no `VLAN_BANDS`, and `scripts/audit_vlan_pairs.py` refused it.
  The audit now takes `--bands '<VLAN_BANDS value>'`, the layout the upgrade
  will set, checks the pre-upgrade pairs against it, and refuses a value that
  differs from a layout the export carries. The upgrade notes and
  `docs/INTERNAL_VLAN_ROLLOUT.md` give the command with `--bands`.
- `scripts/apply_headscale_policy.sh` refused every Ubuntu 24.04 jumpbox once
  any VLAN was protected ("systemd listens on 0.0.0.0:22"): 24.04
  socket-activates sshd, so `ss` lists systemd (pid 1) beside `sshd` on the
  SSH socket. The jumpbox check now accepts systemd as pid 1 on a TCP
  listening socket it shares with `sshd` and no other process, and still
  refuses systemd on any other socket.
- A dry run of `scripts/apply_headscale_policy.sh` with `JUMPBOX_SSH` set
  always said it "would install the protection file and the lab egress
  table", even on a jumpbox that already had them. It now compares the
  installed files, the egress unit and the loaded table with the rendered
  ones, reports nothing to do on the jumpbox when they match, and names each
  difference otherwise. It also reads, without changing it, the set of
  protected VLANs the portal records (`scripts/record_protected_vlans.py
  --show`) and compares it with the protection. `scripts/term_changeover.sh`
  reports `Changeover complete. Every stage has nothing to do.` only when the
  jumpbox and the portal's record also have nothing to do.
- The KOTH setup in `docs/STAGING.md`, `docs/JUMPBOX.md`,
  `docs/INTERNAL_VLAN_ROLLOUT.md` and `docs/KING_OF_THE_HILL.md` exempted
  the portal host from the jumpbox's internal-VLAN drop but never had the
  Headscale policy grant it the lab networks, so its service probes reached
  no box. The portal host's tailnet user now goes in the base policy's
  `group:staff`, and the staging runbook checks that grant before the probes.
- The jumpbox peer check in `scripts/apply_headscale_policy.sh --apply` and
  `scripts/headscale_peer_watchdog.sh` covered roster devices only. On
  Headscale 0.27.1 the jumpbox once never listed the portal host, so every
  KOTH probe saw closed services until Headscale was restarted. The check now
  also covers the nodes holding a `JUMPBOX_TAILNET_STAFF_IPS` address and
  restarts Headscale once when one is missing, as it does for roster devices.
- `DELETE /koth/api/games/<id>` on an ended game failed with HTTP 500 on
  MySQL: the game's destroyed VM records still referenced it. Creating a new
  game wiped every ended game unconditionally, including one whose VMs were
  still being torn down or had failed to tear down, which dropped the records
  of live guests. Both now go through one guarded deletion, under the game's
  lock and on rows read after it: a draft or ended game is deleted with its
  destroyed VM records (KOTH history is not kept) only when every VM record
  of it is marked destroyed, no pending survivor entry names one of its
  guests, and no deploy, end or cleanup of it is running. Otherwise DELETE
  answers 409 with the reason, and creating a new game keeps that ended game
  and refuses its VLANs. An ended game also keeps its VLANs for every other
  allocation until its VM records are all marked destroyed.
- An admin without a VLAN pair of their own (the seeded admin, or any staff
  account not on the roster) could not deploy a group-mode or staff-only lab
  onto a group: `/create` required the requester's own pair on every Proxmox
  deploy, although a group deploy uses the group's. An admin's group deploy
  now needs only the group's pair, and a group without one is refused.
  Students still need their own pair in both modes. A missing pair is now
  answered with HTTP 409 instead of 200.
- A dry run of `scripts/apply_headscale_policy.sh` against a portal still on
  an earlier release stopped with a JSON error ("Could not read the protected
  VLANs the portal records") before comparing the jumpbox: that portal's
  `scripts/record_protected_vlans.py` has no `--show`. The dry run now
  reports the portal's record as not checked, asks for the portal to be
  upgraded first, and still compares the jumpbox.

### Upgrade notes

- **From 1.1.0:** follow the 2.0.0-rc.1 upgrade notes below, which this
  release corrects in place. The pre-upgrade VLAN pair audit now runs with
  `--bands "$NEW_VLAN_BANDS"`, the layout you are about to set, and a site
  that runs King of the Hill puts the portal host's tailnet user in the base
  Headscale policy's `group:staff` (`docs/KING_OF_THE_HILL.md`).
- **From 2.0.0-rc.1:** no schema migration and no new setting. Pull the new
  image and restart the portal first. Then, on the host that runs the
  Headscale steps, run `scripts/apply_headscale_policy.sh` (a dry run) with
  this release's scripts: it should report nothing to do on the jumpbox and
  in the portal's record. It reads that record with the portal image's own
  `scripts/record_protected_vlans.py --show`; against a portal not yet
  upgraded it prints `not checked: the protected VLANs the portal records`
  instead. Run it with `--apply` if it names a difference, and
  reinstall `scripts/headscale_peer_watchdog.sh` where the watchdog runs, so
  it also checks the `JUMPBOX_TAILNET_STAFF_IPS` nodes.
- `/create` answers a missing VLAN pair with HTTP 409 instead of 200. The
  portal's own pages handle both; a script that checked only the status code
  now sees the refusal.
- An ended King of the Hill game whose VM records are not all marked
  destroyed now keeps its VLANs, and deleting it answers 409 until its
  cleanup has finished (`cleanup-vms`).

## [2.0.0-rc.1] - 2026-12-11

### Added

- `scripts/sync_template.sh` takes an optional fifth argument, the target
  VMID, restricted to 8500-8999 so a replica can never land at VMID 9000 or
  above.
- VPN-agnostic access. `VPN_MODE` selects how students reach labs:
  `headscale` (the default, unchanged), `external` (a VPN the portal does
  not run, such as AWS Client VPN or a site-to-site link: the dashboard
  shows `VPN_NAME` with `VPN_INSTRUCTIONS_URL` and/or the plain-text
  `VPN_INSTRUCTIONS`, and never a Headscale key) or `none` (students are
  already on an internal network routed to the labs; no VPN instructions).
  Labs stay private in every mode. `docs/CLOUD_BACKENDS.md` has "Using
  another VPN" and "No VPN (internal network)".
- `AWS_CLIENT_CIDRS`: the networks each AWS deployment's security group
  admits, instead of the hard-coded tailnet. Unset is `100.64.0.0/10`, as
  before; it is required outside `VPN_MODE=headscale`. Startup and the
  preflight refuse `0.0.0.0/0`, anything broader than a `/8`, overlapping
  entries, more than 8, and an overlap with `AWS_LAB_CIDR`. It is read at
  startup: changing it on a live site means stopping and recreating every
  portal process (`docs/CLOUD_BACKENDS.md`, "Changing `AWS_CLIENT_CIDRS` on
  a live site").
- `AWS_ROUTER_INSTANCE_ID` and `GCP_ROUTER_INSTANCE` are optional. Empty
  means router-less: deploys never start or wait for a router, and the
  idle-stop job skips that backend.
- `scripts/preflight_env.py --summary` prints the active VPN mode and, per
  enabled backend, its router and the client networks its labs admit.
  Without the flag its output is unchanged.
- `LAB_BRIDGE` (default `vmbr0`) and `VMID_RANGE` (unset: unchanged
  allocation), which let a staging portal run on an isolated bridge in its own
  VMID range.
- `docs/STAGING.md`, the permanent staging stack and its two-client acceptance
  test.
- `scripts/audit_vlan_pairs.py`, which checks the exported VLAN pairs.
- `scripts/apply_headscale_policy.sh --apply` checks, after the reload, that
  the jumpbox lists every roster device as a peer (`tailscale status --json`
  over SSH to the new `JUMPBOX_SSH`; `JUMPBOX_PEER_WAIT`, default 60 seconds).
  If one is missing it restarts Headscale once, checks again, and fails closed,
  naming the devices. Without the `proxmox` backend there is no jumpbox: the
  check is skipped with a message and `JUMPBOX_SSH` is not needed. An export
  whose `enabled_backends` is empty is refused.
- `scripts/apply_headscale_policy.sh --preflight` checks, without changing
  anything or contacting Headscale, what `--apply` will need: on a Proxmox
  site, that `JUMPBOX_SSH` is set, answers over SSH and reports a Running
  Tailscale. `scripts/term_changeover.sh --apply` runs it before stage 1 and
  refuses on failure, so a missing or stale `JUMPBOX_SSH` can no longer stop
  the changeover after the roster and database have been replaced.
- `scripts/headscale_peer_watchdog.sh`, run from a systemd timer every 5
  minutes (`docs/JUMPBOX.md`, "Headscale peer watchdog"): the same peer check,
  with no policy write. When the jumpbox is Running but roster devices are
  missing, it restarts Headscale once, at most once per
  `HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL` (default 1800 seconds) unless a
  healthy run came in between, and fails loudly when that does not help or the
  jumpbox's Tailscale is down.
- `jumpbox_configure.sh` writes a dnsmasq drop-in,
  `/etc/systemd/system/dnsmasq.service.d/60-jumpbox-limits.conf`
  (`LimitNOFILE=65536`): with all 401 lab VLANs dnsmasq holds about 1,600
  sockets and would not start under systemd's default limit of 1,024.
- Every `jumpbox_configure.sh --apply` installs the lab egress table,
  `inet jumpbox_lab_egress` (its own unit, `jumpbox-lab-egress.service`): lab
  VLANs may forward only to the tailnet (`tailscale0`). Traffic from a lab VLAN
  to the management NIC or any other interface is counted and dropped. It needs
  `nft`; `--apply` refuses without it.
- Staff-only labs: a deployment group with `admin_only: true` (and
  `group_mode: true`) is deployed only by an admin, onto a named student
  group. Students never see it on the launch page, and `/create` answers 403
  to them. The group's members see it on their dashboard read-only: Extend
  and Destroy answer 403 to everyone but admins. The record keeps this
  (`vm_records.staff_managed`), so renaming the group, clearing `admin_only`
  or removing the group leaves live deployments protected. A staff-only lab
  does not take the group's own lab slot, and an admin cannot deploy a second
  live copy of it onto the same group. The catalog check refuses a
  non-boolean value, `admin_only` without `group_mode`, `admin_only` with
  `koth_mode`, a `/` in its display name, and machine names shared with
  another group-mode lab; a KOTH game never uses such a group.

### Changed

- The tailnet range `100.64.0.0/10` is a reserved lab-CIDR range only under
  `VPN_MODE=headscale`.
- Outside `VPN_MODE=headscale`, `/auth/me` and the other user payloads no
  longer carry `headscale_key`.
- The release bundle also carries `app/backends/network_slots.py`, which
  `scripts/preflight_env.py` now loads for the client-network checks.
- The jumpbox serves each student's internal VLAN (200-299 by default,
  `10.<N-100>.1.0/24`), and the entry band ends at 199.
- The Headscale policy grants each student their own internal VLAN on every
  enabled backend.
- `VLAN_BANDS` is the one VLAN layout. It replaces `JUMPBOX_VLAN_BANDS` and
  the group pool settings, and everything else derives from it: the student
  entry and internal pools and their pair offset, the group pools, the roster
  cap (the `entry` band's size) in the seed, the importers and
  `term_changeover.sh`, `audit_vlan_pairs.py`, `migrate_add_vlan.py`, the
  network-slot export (key `config.vlan_bands`, was `jumpbox_vlan_bands`),
  the Headscale policy and the jumpbox's subnets. The default is unchanged
  (`entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2
  group-internal:400-500:300:4`): student pairs 100-199 and 200-299, and
  `migrate_add_vlan.py` still refuses to assign pairs when the pool is
  exhausted, before assigning any. The group entry pool is now exactly the
  `group-entry` band, 300-399; it used to end at 400, the first tag of the
  group-internal pool.
- The portal refuses to start when `VLAN_BANDS` does not parse, lacks one of
  `entry`, `internal`, `group-entry`, `group-internal` or repeats one, has
  overlapping bands, an `internal` band of a different size than `entry` (a
  student's pair is one index into both), a `group-internal` band smaller
  than `group-entry` (each group takes one tag of each), a tag outside
  2-4094 or an invalid address, or, with `aws` or `gcp` enabled, a tag above
  cloud slot 500. It also refuses while a stored user or whitelist pair lies
  outside the `entry`/`internal` bands, and while `VLAN_BANDS` differs from
  the layout recorded in the new `vlan_layout_record` table and any student
  pair is stored (a new offset can move in-band tags to other subnets); the
  message names both layouts. A database with no student pair records the
  layout on first start; one that already holds pairs refuses to start until
  `scripts/migrate_add_vlan_layout_record.py --bands <layout>` (or
  `--site-env <path>`) has seeded the layout those pairs were numbered
  under, validated against every stored pair.
  `scripts/accept_vlan_layout.py` (dry run by default) lists every student
  network that moves and, with `--apply`, records the new layout; its
  live-VM and admission check and the write run in one transaction under the
  deployment admission lock. Deployment admission refuses, under the same
  lock, when the recorded layout is not the process's own (`restart
  required`), so a portal left running on the old layout cannot place labs
  after an accept. A group or KOTH game with an explicit VLAN
  outside every band still starts, with a warning naming it.
- `scripts/build_students_merged.py` takes the VLAN layout explicitly,
  `--site-env <path>` or `--bands <VLAN_BANDS>`, and refuses to run without
  one; `term_changeover.sh` passes the `VLAN_BANDS` it loaded.
- `scripts/apply_headscale_policy.sh` (every mode) refuses on a Proxmox site
  while the portal's exported `VLAN_BANDS` differs from `VLAN_BANDS` in
  `scripts/site.env` (else the default), the layout the jumpbox routes.
  `jumpbox_configure.sh` reads `VLAN_BANDS` and refuses a leftover
  `JUMPBOX_VLAN_BANDS`, which would otherwise fall back to the default bands.
  `scripts/preflight_env.py` applies the same `VLAN_BANDS` rules (except the
  stored-pair check, which needs the database) and reports each removed
  setting still in the `.env`.
- `jumpbox_configure.sh --isolate-vlans` (J2) drops VLAN-to-VLAN forwarding
  only; lab egress moved to its own table (above), which does not wait for J2.
  `--allow-vlans` (KOTH) still exempts VLAN-to-VLAN traffic only.
- **On Proxmox, group and KOTH internal networks are no longer reachable
  straight from the VPN**; players reach them by pivoting through a host on
  the entry network. The Headscale policy grants a group its entry network
  only (both directions) and a KOTH game its entry network only, and refuses
  a base rule that would reopen a protected network for a roster device. A
  student's own entry and internal networks are unchanged (an
  individual-only site renders byte for byte as before). **Not yet
  enforced on the cloud backends or through another VPN:** their grants
  and router advertisements are unchanged (byte for byte), so a group's
  AWS or GCP internal slot stays reachable from the VPN.
- The jumpbox advertises one `/24` per VLAN in `VLAN_BANDS` instead of
  `10.0.0.0/8` (`jumpbox_netgen.py routes`): Headscale sends a client every
  advertised route that overlaps a network it is granted, so the covering
  route shadowed a player's own route through a pivot host.
- The lab egress table also drops traffic between `tailscale0` and every
  group's and non-ended KOTH game's internal VLAN, in both directions,
  except for `JUMPBOX_TAILNET_STAFF_IPS` (single addresses of live
  non-roster nodes: staff devices, the portal host). The set comes from the
  portal's assignments through `apply_headscale_policy.sh --apply`, which
  installs it as `/etc/jumpbox/tailnet-protection.json` and verifies the
  loaded table; `jumpbox_configure.sh` refuses to run without that file.
  IP forwarding moved out of the sysctl file into the lab egress unit,
  which switches it on only after the table has loaded.
- Protected networks require a staff-only jumpbox: while any VLAN is
  protected, the apply script refuses unless the staff-only SSH filter is
  loaded, admits no roster device, and no proxy-capable service listens on
  the jumpbox.
- The portal starts a Proxmox group deployment or a KOTH deploy only after
  the apply script has recorded its internal VLAN (new table
  `protected_vlans`, `scripts/record_protected_vlans.py`), and never hands a
  recorded VLAN out as an entry VLAN or a student's internal VLAN.
- `/list` and `/api/vms` show a group's labs to its current members only. A
  student who left a group no longer sees, through having deployed it, a lab
  that group still owns; `/api/vms/<id>`, Extend and Destroy already refused
  them.
- `/create` makes its slot and duplicate decisions under the deploy lock,
  from the database as it is after the lock is taken: a deploy that another
  request committed meanwhile is seen, and a student whose group changed
  meanwhile gets 409 "Your group changed; reload and try again".
- The deploy pre-flight acts only on machines its records prove belong to the
  lab being deployed. A machine with one of the lab's names that another lab
  tracks now answers 409 "Another lab already uses the machine name ...;
  nothing was changed" instead of being destroyed as a straggler or counted
  as already deployed. A guest waiting in the failed-deploy fallback files
  counts as its failed deploy's. The ownership is checked again right
  before each destroy, and a failed deploy's cleanup takes only guests it
  launched itself (or that no record or survivor entry claims), and never
  rewrites another deployment's record.
- When the provider inventory or the failed-deploy fallback files cannot be
  read, `/create` refuses with 503 and changes nothing; it used to go ahead
  as if no machine of the lab existed.
- Extend and Destroy check the user's rights again under each machine's
  lifecycle lock, so an account disabled, an admin demoted or a member moved
  to another group while the request waited no longer acts.

### Documentation

- README, `docs/README.md`, `docs/DEVELOPMENT.md`, `docs/DEPLOYMENT.md`, `docs/AUTHENTICATION.md`, `docs/KING_OF_THE_HILL.md`, `docs/RELEASING.md`, `docs/DOCKER.md`, `docs/STUDENT_GUIDE.md`, `docs/LOCAL_TEST_INSTANCE.md`, `tests/README.md`, `CONTRIBUTING.md`, `VLAN_MIGRATION_GUIDE.md` and `TESTING_ALERTS.md` brought in line with the code (registration needs the SIS User ID; a local test instance needs a `VLAN_BANDS` that holds its test pair) (backends are `proxmox`, `aws` and `gcp` only; `VPN_MODE`; `VLAN_BANDS` and the recorded layout; KOTH claim modes and protected internal networks; student groups; latest tag versus `main`). The superseded refactoring, authentication-implementation and deployment-groups notes were removed. `PROXMOX_PORT`, `APP_PORT`, `MIN_FREE_MEMORY_GB`, `ADMIN_FULL_NAME`, `ADMIN_EMAIL` and `ADMIN_STUDENT_NAME` were removed from `.env.example`: no code reads them.

### Removed

- The image builder (`scripts/image_build/`), added after 1.1.0 and never in a
  release, moved to its own public repo, `Ragnar-Security/lab-image-builder`.
- `GROUP_ENTRY_VLAN_MIN`, `GROUP_ENTRY_VLAN_MAX`, `GROUP_INTERNAL_VLAN_MIN`,
  `GROUP_INTERNAL_VLAN_MAX` and `JUMPBOX_VLAN_BANDS`, replaced by
  `VLAN_BANDS`, and `app.config.get_group_vlan_ranges()`. A value left in the
  portal's environment is reported by a startup warning and otherwise ignored.

### Fixed

- Card text on the dark theme was near-invisible (dark text on the dark card
  background), which hid the VPN setup instructions on the student page;
  `.card` now sets the theme's text colour.
- An open KOTH scoreboard stream re-checked its session (logout, disabled
  account) on every frame. Every tab wakes on the same publish, so each tick
  checked out one pooled database connection per open tab at the same
  moment. Measured: 90 tabs drove MySQL to 97 connections, and 200 tabs to
  150, the whole pool (50 + 100), on every tick; anything else needing a
  connection then waits, up to `pool_timeout`. Each stream now checks every
  `KOTH_STREAM_REVALIDATE_SEC` (default 60) from a random phase, and ends
  within that many seconds of a logout, password change, disabled or deleted
  account, or of its game no longer being the active one.
- Ending a KOTH game from the admin page left every open scoreboard stream
  running: open pages were never told the game had ended, and the streams
  stayed open until the tab closed. The end button now publishes `game_ended`, as
  the game timer already did, and a stream closes after delivering it; the
  browser reconnects to a stream that follows the next game. Both the end
  button and the timer now mark the game ended and publish `game_ended`
  before destroying the VMs, so scoreboards no longer wait for the serial
  Proxmox teardown. The `game_ended` event no longer carries
  `destroyed_vms` (no client read it); the end button's response still does.
- On MySQL, `db.create_all()` built `koth_flag_submissions` with a plain
  `UNIQUE(flag_id, team_id)`, because the model's partial index is
  SQLite-only. Wrong guesses are recorded against the game's first flag, so a
  team's second wrong guess returned 500 and its first one blocked that flag
  for the team. The model now declares the generated `accepted_singleton`
  column `migrate_add_koth.py` already created, and the unique index uses it.
- The production and release stacks ignored the `KOTH_*` settings in `.env`
  (`KOTH_DEFAULT_SCAN_INTERVAL_SEC` and the other nine `app/config.py`
  reads): their Compose files never passed them to the portal container. The
  development stack already read them, because it mounts `.env`. Every
  Compose file now passes them; unset keeps the code defaults.

### Upgrade notes

- **This is a major release:** `JUMPBOX_VLAN_BANDS` is renamed `VLAN_BANDS`
  with a new required `internal` band, and the `GROUP_*_VLAN_*` settings are
  removed.
- **Upgrade from 1.1.0 in this order.** Every command runs from the new
  image, with the old portal stopped, and every step stops the upgrade when
  it fails. The schema migrations come first because the new code, including
  `scripts/accept_vlan_layout.py`, reads the columns they add (the accept
  counts `vm_records` rows, which selects `vm_records.staff_managed`).
  `docker compose` here is the site's own stack: a host that builds from the
  checkout and has no `COMPOSE_FILE` in `.env` runs
  `export COMPOSE_FILE=docker-compose.prod.yml` first. The full runbook is
  `docs/INTERNAL_VLAN_ROLLOUT.md`, section 2; `docs/PRODUCTION_DEPLOYMENT.md`
  step 3 has the same commands.
  1. **Record the pre-upgrade layout** and set the new one in `.env` and
     `scripts/site.env` (the `VLAN_BANDS` item below).
  2. **Build or pull the new image** (`docker compose build vm-automation`,
     or `docker compose pull vm-automation` for a released image), end any
     KOTH game, **then stop the old portal:** `docker compose stop
     vm-automation`.
  3. **Run every schema migration.** This release adds
     `migrate_add_protected_vlans.py`, `migrate_koth_flag_submission_index.py`
     (it refuses, with exit 2, while a KOTH game is active) and
     `migrate_add_staff_managed.py`; the others come from earlier releases
     and skip what is already present.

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

     Go on only after `migrations: ok`.
  4. **Seed the layout record with the pre-upgrade layout, then dry-run the
     accept:**

     ```bash
     docker compose run --rm -T vm-automation \
       python scripts/migrate_add_vlan_layout_record.py --bands '<pre-upgrade layout>' \
       && docker compose run --rm -T vm-automation python scripts/accept_vlan_layout.py
     ```

     The dry run lists every student network that moves and exits non-zero
     on a blocker. Any entry network in the list means the new `VLAN_BANDS`
     is wrong: stop and fix it.
  5. **Accept:** `docker compose run --rm -T vm-automation python
     scripts/accept_vlan_layout.py --apply`.
  6. **Start the new portal:** `docker compose up -d`.

  The previous release runs on the migrated schema; a rollback needs no
  database restore unless a migration itself failed.
- `VPN_MODE` defaults to `headscale`, `AWS_CLIENT_CIDRS` to the tailnet, and
  a configured router behaves exactly as before; existing security groups
  already match the default rule set.
- `docker-compose.prod.yml` passes the new `VPN_MODE`, `VPN_NAME`,
  `VPN_INSTRUCTIONS_URL`, `VPN_INSTRUCTIONS` and `AWS_CLIENT_CIDRS`; a site
  using its own compose file must add them to use the new modes.
- **Apply this release only at a term changeover, in this order.** The full
  operator runbook, with every check and the rollback, is
  `docs/INTERNAL_VLAN_ROLLOUT.md`; it uses `docs/JUMPBOX.md` and
  `docs/TERM_CHANGEOVER.md`. In outline:
  1. **Preconditions.** Before deploying, set `NEW_VLAN_BANDS=` to the
     `VLAN_BANDS` value the upgrade will set (the new default below, or your
     converted layout) and run, from the new release's checkout,
     `docker exec <PORTAL_APP_CONTAINER> python scripts/export_network_slots.py | python3 scripts/audit_vlan_pairs.py --bands "$NEW_VLAN_BANDS" -`.
     The pre-upgrade export has no `VLAN_BANDS`, so the audit checks its
     pairs against that layout and refuses to run without `--bands`.
     It must print `ok`; fix any offending rows first. Set `JUMPBOX_SSH` in
     production's `scripts/site.env` (Proxmox sites), and make sure the
     operator machine can SSH to the jumpbox and run `tailscale status --json`
     there.
  2. **Deploy the portal** in the order above. Leave `LAB_BRIDGE` and
     `VMID_RANGE` unset (`docker-compose.prod.yml` passes them through
     empty). Stored tags do not change. Then run
     `scripts/apply_headscale_policy.sh --preflight` with this release's
     scripts; it must end with `preflight passed`. Not before: it renders the
     policy from the portal's export, which has no `VLAN_BANDS` until the
     portal is upgraded.
  3. **Adopt the jumpbox.** First remove `JUMPBOX_TS_ROUTES` from every
     place `jumpbox_configure.sh` reads it: the `site.env` it actually uses
     (`jumpbox/site.env` on the jumpbox, or the file `SITE_ENV_FILE` names,
     as well as `scripts/site.env`) and the invoking shell's environment. The
     script refuses to run while it is set. Then re-run
     `jumpbox_configure.sh --apply`; a hand-built
     jumpbox is adopted first (`docs/JUMPBOX.md`). This installs the lab egress
     table, which removes any egress a hand-built jumpbox gave lab VMs toward
     the management network or the internet (no lab needs outbound internet
     during a session; package installs belong in the image builder). Then
     `jumpbox_configure.sh --apply --ssh-staff-only`, so a lab VM cannot SSH to
     the jumpbox. Verify both: the egress counter rises for a lab-VM ping to
     the management gateway, and a lab VM's SSH to the jumpbox is refused
     while staff SSH works.
  4. **Audit the templates.** Set `internal_nic: false` on every
     single-machine individual entry point.
  5. **Run the changeover.** `scripts/term_changeover.sh --apply` runs the
     policy preflight, then its four stages; stage 4 re-applies
     `scripts/apply_headscale_policy.sh` and must end with `verified: the
     jumpbox lists every roster device as a peer.` Install the Headscale peer
     watchdog timer.
  6. **J2 only after the J1 evidence gate.** `jumpbox_configure.sh --apply
     --no-try --isolate-vlans [--allow-vlans <list>]`, only after the
     log-only J1 reading (at least 7 days, every cross-VLAN flow accounted
     for) has been accepted, and with the agreed KOTH list.
  7. **AD labs only after J2.** No two-machine AD lab is enabled until J2 is
     live and the access check shows no student reaching another student's
     networks.
- Headscale 0.27.1 can leave the jumpbox without peers after the jumpbox's
  Tailscale reconnects, and then no student reaches any lab. The watchdog
  restarts Headscale once when that happens; `scripts/apply_headscale_policy.sh
  --apply` after any jumpbox reboot or Tailscale restart does the same check.
- **`VLAN_BANDS` replaces `JUMPBOX_VLAN_BANDS` and the `GROUP_*_VLAN_*`
  settings, and the old value does not carry over.** `VLAN_BANDS` requires
  an `internal` band, which no `JUMPBOX_VLAN_BANDS` value had (the old
  default was `entry:100-200:0:0 group-entry:300-399:200:2
  group-internal:400-500:300:4`), so the old value under the new name stops
  the portal from starting. First record the old value: the value of
  `JUMPBOX_VLAN_BANDS` in the pre-upgrade `.env`, or the old default where
  it was unset. It seeds the layout record. Then make the same change in the
  portal's `.env` and in `scripts/site.env`: delete `JUMPBOX_VLAN_BANDS` and
  every `GROUP_ENTRY_VLAN_*` / `GROUP_INTERNAL_VLAN_*` line, and either leave
  `VLAN_BANDS` out to take the new default (`entry:100-199:0:0
  internal:200-299:100:1 group-entry:300-399:200:2
  group-internal:400-500:300:4`) or set it to a converted layout that adds
  an `internal` band the size of `entry`, overlapping no other band, with
  customised group pools expressed as the `group-entry` and `group-internal`
  bands (the jumpbox routes the same bands; `docs/JUMPBOX.md`, "Address
  plan"). The old names are no longer read.
  `docker-compose.prod.yml` (and the development `docker-compose.yml`, which
  passed no band setting before) now pass `VLAN_BANDS`; a site with its own
  compose file must pass it instead of `JUMPBOX_VLAN_BANDS`. Seed the layout
  record with `scripts/migrate_add_vlan_layout_record.py --bands '<old
  value>'` (or `--site-env <a copy of the pre-upgrade site.env>`, which reads
  `VLAN_BANDS`, then `JUMPBOX_VLAN_BANDS`, then the old default) after the
  schema migrations, as in the upgrade order above. It is required while
  student pairs are stored; a site without one may omit it. Then accept the
  release's layout with `scripts/accept_vlan_layout.py` (dry run, then
  `--apply`). Startup then refuses while a stored
  student pair lies outside the `entry`/`internal` bands, or while
  `VLAN_BANDS` differs from the recorded layout with student pairs stored:
  change the layout between terms with `scripts/accept_vlan_layout.py`
  (`docs/JUMPBOX.md`, "Address plan"), or set `VLAN_BANDS` back to the
  recorded layout. Callers of
  `build_students_merged.py` must add `--site-env` or `--bands`. Update the
  portal and the operator checkout together: the export's band key is now
  `vlan_bands`, and `apply_headscale_policy.sh` refuses an export without it.
- **Group and KOTH internal networks on Proxmox need a pivot from the VPN.**
  A lab whose student-facing hosts sit on a group or KOTH internal network
  must move them to the entry network first. Run
  `scripts/migrate_add_protected_vlans.py` before the new portal starts. Then,
  in one maintenance window, in this order:
  1. **Pause player access.** End running KOTH games and destroy group
     deployments, and announce the window. The new portal refuses Proxmox
     group and KOTH deployments until step 3 has recorded their internal
     VLANs, so none can start in between.
  2. **Prepare the jumpbox.** It must be staff-only: `jumpbox_configure.sh
     --apply --ssh-staff-only` with `JUMPBOX_SSH_STAFF_IPS` naming no student
     device, no student login and no proxy service on it (`docs/JUMPBOX.md`,
     "Staff-only SSH"). In the operator's `scripts/site.env`, set
     `JUMPBOX_TAILNET_STAFF_IPS` to the staff devices that need the internal
     networks and, when KOTH runs, the portal host's tailnet address.
     `JUMPBOX_TS_ROUTES` must already be removed (the "Adopt the jumpbox"
     step). `JUMPBOX_SSH` must have passwordless `sudo`. The jumpbox must be
     a tagged node: if it joined untagged, tag it in place with `headscale
     nodes tag` on the verified node ID, without leaving the tailnet
     (`docs/JUMPBOX.md`, "Tagging a jumpbox that joined untagged"). Its
     re-enrollment fallback takes every lab off the VPN until the routes are
     served again, so it needs a window that drains individual labs too.
  3. **Install and verify the firewall, then load the narrowed policy.**
     `scripts/apply_headscale_policy.sh` (dry run), then `--apply`. It
     derives the protected VLANs and checks the staff exemptions and the
     jumpbox; installs `/etc/jumpbox/tailnet-protection.json`, the lab egress
     table and its unit on the jumpbox and verifies the loaded table (this
     reload also hands IP forwarding to the unit); only then installs,
     reloads and verifies the Headscale policy and the jumpbox's peers; and
     finally records the protected VLANs in the portal. Any failure stops it
     before the next step.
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

  **Rollback**, in the reverse order, also with player access paused. First
  decide whether to roll back at all or to fix forward: after students have
  used the release, a rollback undoes their enrolled devices, deployments and
  access (`docs/INTERNAL_VLAN_ROLLOUT.md`, section 8, "Decide first"). Then,
  on the jumpbox advertise `10.0.0.0/8` beside the list, approve it, then
  withdraw the list; re-apply the previous release's policy with its own
  `apply_headscale_policy.sh`; write `{"vlans": [], "staff_ips": []}` to the
  protection file and re-run `jumpbox_configure.sh --apply` (or reload the
  table rendered from it), which leaves the lab egress table without the
  tailnet drop; roll the portal back (`protected_vlans` is ignored by the
  previous release); verify individual access. Keep group and KOTH access
  closed until the policy and firewall in force enforce the isolation, and,
  if the jumpbox was tagged or re-enrolled since the Headscale backup, match
  its identity and tag to the restored database before reopening (the same
  section). Then reopen.
- Run `scripts/migrate_koth_flag_submission_index.py` with the other
  migrations, **between games**: it copies `koth_flag_submissions`
  (`ALGORITHM=COPY, LOCK=SHARED`), so reads continue and flag submissions
  wait until it finishes, and it refuses while a game is active unless given
  `--during-game`. Measured on MySQL 8.0: 0.3 s for 2,000 rows, 0.6 s for
  20,000, 2.3 s for 200,000, 17 s for 1,000,000. Run it with `--check` first
  to see the row count and what it would change. It repairs a table
  `db.create_all()` created and does nothing on one `migrate_add_koth.py`
  created. Check afterwards with `SHOW CREATE TABLE koth_flag_submissions`:
  the unique key must list `accepted_singleton`.
- New optional setting `KOTH_STREAM_REVALIDATE_SEC` (default `60`): the
  longest an open scoreboard stream outlives a logout, password change,
  disabled or deleted account, or the end of its game.
- Run `scripts/migrate_add_staff_managed.py` with the other migrations,
  before the new portal starts. It adds `vm_records.staff_managed` (`BOOLEAN
  NOT NULL DEFAULT FALSE`); existing rows become ordinary labs, and the
  previous release keeps working on the migrated schema. A catalog without
  `admin_only` behaves as before.
- **Rolling back to 1.1.0 with staff-only labs in use.** 1.1.0 ignores
  `admin_only`, so it would show those groups to students and let members
  destroy their labs, and it imports a failed-deploy survivor line without
  its `staff_managed` field. Before the rollback:
  1. have an admin destroy every live staff-managed deployment
     (`SELECT vmid FROM vm_records WHERE staff_managed AND NOT destroyed`
     must return nothing);
  2. make sure no staff-managed survivor waits in the failed-deploy fallback
     files (`UNTRACKED_SURVIVORS_FILE`, by default under `data/`, and the
     same path with `.importing` appended): no line may carry
     `"staff_managed": true`. If one does, let the portal import it (it
     does on start and on every expiry pass, once the database answers)
     and destroy the deployment, or destroy the guest by hand and remove
     its line;
  3. switch to a `templates.yaml` without the `admin_only` groups.

  Stop the portal for the switch. Keep the migrated database and `data/`;
  1.1.0 reads them. Restore the pre-upgrade backup only when a migration
  itself failed and nothing has been written since. 1.1.0 reads the layout
  as `JUMPBOX_VLAN_BANDS`: in `.env` and `scripts/site.env`, delete
  `VLAN_BANDS` and restore `JUMPBOX_VLAN_BANDS` to the recorded pre-upgrade
  layout. The full procedure is `docs/INTERNAL_VLAN_ROLLOUT.md`, section 8,
  item 5.

## [1.1.0] - 2026-11-14

### Added

- Lab VMs on Amazon EC2 and Google Compute Engine beside Proxmox.
  `ENABLED_BACKENDS` selects the backends; a deployment group's `backend:`
  (or a machine's) selects where its labs go, with the machine spec in an
  `aws:` or `gcp:` block. Every cloud resource carries the `LAB_SITE_ID`
  ownership tag, launches without a public address into a private slot
  subnet with no direct TCP/UDP route to public addresses (the provider's
  DNS resolver stays reachable until blocked separately), and is capped by
  `AWS_MAX_VMS` / `GCP_MAX_VMS`. Per-deployment security groups and firewall
  rules isolate deployments; one subnet router per cloud is started on
  demand and stopped when idle. Operator runbook: `docs/CLOUD_BACKENDS.md`.
- The orphan reaper sweeps each enabled cloud's site inventory as well as
  Proxmox, deleting only on positive evidence that nothing owns a resource.
- A per-student Headscale policy (`scripts/apply_headscale_policy.sh`, dry run
  by default): each roster login reaches only its own and its groups' lab
  networks, and the non-ended KOTH arenas, on every backend.
- `jumpbox_configure.sh --isolate-vlans [--allow-vlans LIST]` drops traffic
  routed between lab VLANs on the jumpbox (`docs/JUMPBOX.md`).
- Opt-in live contract runs against real AWS and GCP accounts
  (`LIVE_AWS=1`, `LIVE_GCP=1`; `tests/live/README.md`).

### Changed

- `vm_records` carries each VM's backend identity (`backend`,
  `provider_id`, `deployment_id`, `network_slot`); every lifecycle path
  dispatches through the record's backend.
- Proxmox settings are required only while `proxmox` is enabled, so a
  cloud-only portal can start.
- `docker-compose.prod.yml` passes the backend settings into the app
  container; an empty value behaves as unset.

### Fixed

- `jumpbox_configure.sh` no longer dies at its first diff with
  `unrecognized arguments` on Ubuntu 24.04's Python 3.12.3, the jumpbox's
  `python3`: `jumpbox_netgen.py` accepts options between its command and
  its files.
- `term_changeover.sh` keeps exported `HEADSCALE_BASE_POLICY` and
  `HEADSCALE_POLICY_FILE` values over `scripts/site.env`, as
  `apply_headscale_policy.sh` already did.
- `term_changeover.sh` reports every file it replaces as `backup: <path>` or,
  when there was no old file, `absent-before: <path>`. It used to print a
  key-file and a portal-roster backup path even when no backup was written,
  and nothing for a local roster created from nothing, so a rollback either
  failed on a missing backup or left the incoming file behind.
  `docs/TERM_CHANGEOVER.md` "Rollback" now undoes each line with one
  `undo_file` function (copy back, or delete); `docs/INTERNAL_VLAN_ROLLOUT.md`
  Procedure R uses it. The other lines changed form too: the database and
  MySQL dump lines are now `backup:`.
- A destroy, expiry or failed-deploy cleanup in the first ~10 s after a
  Proxmox clone is no longer refused with "guest identity could not be
  verified". The cluster listing reports a fresh guest's name empty (or the
  previous guest's, at a reused VMID) until pvestatd's next broadcast; when
  only the name disagrees, the guest's own config on its node now decides.
  A config naming another guest still refuses.
- Every Proxmox destroy (student, expiry, admin, failed-deploy cleanup) and
  the orphan reaper re-read the guest's identity immediately before the
  delete, after the stop (which may wait up to a minute), and the reaper also
  before the stop. A guest that took the VMID in that window is refused and
  kept; a guest already gone counts as destroyed. v1.0.0's destroy paths
  checked once, before the stop; its reaper trusted the sweep's listing.
- The idle cloud-router stop logs "Stopped the … router" only when it
  issued the stop, not when the router was already stopped or stopping.

### Upgrade notes

- **Back up the database first** (`scripts/backup-database.sh`) and record the
  running commit or image as the rollback target.
- **Run the new migration, with the earlier ones, before the new code
  starts.** `migrate_add_vm_backend.py` adds the four `vm_records` columns and
  an index; existing rows become `backend='proxmox'`. All are idempotent.

  The running v1.0.0 image does not contain `migrate_add_vm_backend.py`, so
  copy each script from the upgraded checkout into the running container and
  run it there (the scripts need only SQLAlchemy). Use plain `docker compose`
  on a host whose `.env` sets `COMPOSE_FILE`:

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

- **Proxmox-only sites change nothing else in normal operation.** Two
  behaviours differ while the Proxmox API is unreachable: `/extend` saves the
  new expiry in the database and returns `success: true` with
  `extended_count: 0`, where v1.0.0 refused the whole extend (the guest's
  own `Expires:` line keeps the old time until an extend reaches Proxmox;
  the orphan reaper does not act on it while the record exists); and
  `/list` shows each VM as "state unknown, listing unverified", where
  v1.0.0 failed the request. `ENABLED_BACKENDS` unset or
  `proxmox` keeps today's behaviour. The new variables are `ENABLED_BACKENDS`
  and `LAB_SITE_ID`; `JUMPBOX_VLAN_BANDS` (default the jumpbox's bands); and,
  only when that cloud is enabled, `AWS_REGION`, `AWS_AVAILABILITY_ZONE`,
  `AWS_LAB_VPC_ID`, `AWS_LAB_CIDR`, `AWS_ROUTER_INSTANCE_ID`, `AWS_MAX_VMS`,
  `AWS_ROUTER_IDLE_MINUTES`, `AWS_LAUNCH_TIMEOUT_SECONDS`,
  `AWS_TERMINATE_TIMEOUT_SECONDS`, `GCP_PROJECT`, `GCP_REGION`, `GCP_ZONE`,
  `GCP_NETWORK`, `GCP_LAB_CIDR`, `GCP_ROUTER_INSTANCE`, `GCP_MAX_VMS`,
  `GCP_ROUTER_IDLE_MINUTES` and `GCP_OPERATION_TIMEOUT_SECONDS`
  (`.env.example`). A Proxmox node named `aws` or `gcp` is no longer
  supported: startup refuses such a `FIXED_NODE`, and admission never
  places a VM on a node of that name.
- **Enabling a cloud** follows `docs/CLOUD_BACKENDS.md`: operator-created
  VPC, router and IAM, a vCPU quota increase before the first class,
  complete lab images (labs have no direct TCP/UDP route to public
  addresses; the provider's DNS stays reachable until blocked separately,
  which the runbook requires before students use the cloud), and
  credentials through an instance role or an untracked compose override,
  never a tracked file.
- **Operator steps after the upgrade, not part of it:** the Headscale
  policy (`scripts/apply_headscale_policy.sh --apply`) and jumpbox
  `--isolate-vlans`. The policy cuts the blanket `autogroup:member` rule down
  to its `autogroup:self` part, which also changes what students reach on
  Proxmox; move any other access it gave that must stay into explicit rules
  in `config/headscale-acl.json` first. Any other base rule whose `src`
  includes `autogroup:member` or `*` must grant only `autogroup:self`, or
  the render refuses to run.
- **Still one gunicorn worker.**
- **Rollback** to v1.0.0 needs no database restore (it ignores the new
  columns) **only while no cloud records and no cloud failed-deploy survivor
  lines exist**: v1.0.0 would treat a cloud record as a Proxmox guest and
  never destroy its machine, and would set a cloud line in
  `data/untracked-survivors.jsonl` / `.importing` aside as corrupt. Before
  rolling back, run both checks in the rollback step of
  `docs/PRODUCTION_DEPLOYMENT.md`; tear the clouds down
  (`docs/CLOUD_BACKENDS.md`, "Teardown and incident response") and drain the
  survivor files on the new release until both are clean.

## [1.0.0] - 2026-10-27

The first public release. Earlier builds were never versioned; their
`/auth/health` did not report a version.

### Added

- Apache-2.0 license, `NOTICE`, `SECURITY.md`, and a secret-scanning
  configuration. Site-specific values (domains, hosts, staff, the lab
  catalog, branding) live only in untracked operator files, created from the
  committed examples (`.env.example`, `templates.example.yaml`,
  `scripts/site.env.example`, `config/headscale-acl.example.json`).
- Admin-issued, single-use password reset links, with one live link per
  student. `SEED_ADMIN_ACCOUNT` makes the generic admin account optional.
- Database-backed coordination tables for node-memory and VMID reservations,
  the VMID high-water mark and the password-reset limiter
  (`app/coordination.py`).
- An `alert_outbox` table: deletion-failure and orphan-reaped alerts are
  queued in the same commit as the state they report and delivered by the
  expiry loop, with retries and backoff.
- Failed-deploy guests that cannot be recorded during a database outage are
  written to a fallback file under `data/` and imported once the database is
  back, so the expiry loop still removes them.
- The expiry loop retires the record of a guest deleted by hand in Proxmox
  once fresh inventory has confirmed it missing.
- Jumpbox tooling that rebuilds the lab router: `jumpbox_provision.sh`,
  `jumpbox_configure.sh` (VLAN gateways, DHCP, optional Tailscale, SSH-key-only
  login, monitoring, and an optional staff-only SSH filter) and
  `jumpbox_accounts.sh`; see `docs/JUMPBOX.md`.
- Headscale pre-auth key rotation (`scripts/rotate_headscale_keys.sh`) and the
  term changeover procedure (`scripts/term_changeover.sh`).
- `/auth/health` reports `version` and, for release images, `revision`.
- Versioned release images on GHCR with build provenance and SBOM
  attestations, and a deploy bundle on each GitHub Release
  (`docs/RELEASING.md`).

### Changed

- Images install exactly the packages pinned in `uv.lock`, with hash
  checking; gunicorn is 23.0.0.
- The orphan reaper runs after the expiry pass and stops starting guests past
  a per-sweep time and guest budget, so it cannot hold up expiry. Alert
  delivery has its own per-pass budget.
- `/extend` and `/destroy` act on one deployment, chosen by
  `deployment_scope`, instead of every deployment sharing a name.

### Fixed

- An extension that committed while the expiry worker was processing the
  same VM could be destroyed anyway.
- The orphan reaper reported failures for guests that had already gone,
  because Proxmox answers a missing guest with HTTP 500, not 404.

### Security

- Logout revokes every copy of a session (`users.session_version`).
- Production refuses an admin password shorter than 16 characters while the
  admin account is seeded.
- MySQL is published on the loopback interface only.

### Upgrade notes

For operators upgrading a deployment that runs a pre-release build. A host
that runs a checkout of the older repository this one replaced follows
"Migrating an existing checkout to this repository" in
`docs/PRODUCTION_DEPLOYMENT.md` first.

- **Back up the database first** (`scripts/backup-database.sh`) and record the
  running commit or image as the rollback target.
- **Run all six migrations before the new code starts.** Each is idempotent
  and only adds columns, an index or tables, so the old code keeps working
  while they run. Skipping one is not safe: `db.create_all()` never adds
  columns to an existing table, and the new code reads them on every request.

  ```bash
  for migration in migrate_koth_claim_mode.py migrate_add_session_version.py \
                   migrate_vm_deletion_retry.py migrate_add_password_reset_tokens.py \
                   migrate_add_coordination_tables.py migrate_add_alert_outbox.py; do
    docker compose -f docker-compose.prod.yml exec -T -w /app vm-automation \
      python scripts/$migration
  done
  ```

  If the running image does not contain a migration yet, copy it in for the
  run; "Redeploy an Existing Production Host" in
  `docs/PRODUCTION_DEPLOYMENT.md` shows how.
- **New optional environment variables.** All have defaults; set them in
  `.env` only to change the default.
  - `ORPHAN_REAPER_MAX_PASS_SECONDS` (default 120) and
    `ORPHAN_REAPER_MAX_PASS_GUESTS` (default 10): per-sweep budget of the
    orphan reaper.
  - `DISTRIBUTED_VM_LOCKS` (default false): VM lifecycle locks through MySQL
    `GET_LOCK`. Keep it false while running one gunicorn worker.
  - `UNTRACKED_SURVIVORS_FILE` (default `data/untracked-survivors.jsonl`):
    where failed-deploy guests are recorded during a database outage. It must
    stay on the persistent `data/` mount.
  - `ALERT_DISPATCH_MAX_PASS_SECONDS` (default 20) and
    `ALERT_DISPATCH_MAX_PASS_ALERTS` (default 50): per-pass budget of alert
    delivery.
- **Breaking:** `POST /destroy` and `POST /extend` require
  `deployment_scope=individual` or `deployment_scope=group`; a request
  without it is refused. The bundled pages send it. A student whose browser
  still has the old JavaScript gets an error from the Extend and Destroy
  buttons until a hard refresh (Ctrl+Shift+R, or Cmd+Shift+R on macOS).
  Scripts that call these endpoints must add the field.
- **Still one gunicorn worker.** Do not raise `workers` in `gunicorn.conf.py`:
  the scheduler, the live scoreboard event bus, the reaper schedule and alert
  delivery are still per-process.
- **Rollback:** the old code ignores the added columns and tables, so going
  back to the previous build needs no database restore. The old code does not
  deliver alerts still pending in `alert_outbox`, and does not read the
  failed-deploy survivor files; see the rollback step in
  `docs/PRODUCTION_DEPLOYMENT.md`.

[Unreleased]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0...HEAD
[2.0.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0-rc.3...v2.0.0
[2.0.0-rc.3]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0-rc.2...v2.0.0-rc.3
[2.0.0-rc.2]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0-rc.1...v2.0.0-rc.2
[2.0.0-rc.1]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v1.1.0...v2.0.0-rc.1
[1.1.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/releases/tag/v1.0.0
