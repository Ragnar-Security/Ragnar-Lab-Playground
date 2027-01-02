# Term changeover

This procedure replaces one semester roster across Headscale and the production portal, then
applies the Headscale policy for the new roster. It runs four stages, in order: Headscale users and
keys, the mounted roster file, the production database, and the Headscale policy.

The script changes no Proxmox VM or template.

The script never touches a dojo repository.

The changeover that upgrades a site to per-student internal VLANs runs inside
a longer procedure (portal deploy, jumpbox adoption, smoke test, rollback):
follow `docs/INTERNAL_VLAN_ROLLOUT.md` for that one.

## Before you start

**Upgrade Headscale before running a changeover or key rotation.** Both
require Headscale 0.29.8 or a later 0.29.x; 0.30 and later are not supported.
Run `docker compose exec -T headscale headscale version` in the Headscale
Compose directory to check the running version.

On the first changeover after the upgrade, expect a new key for every
carried-over user whose key has not already been rotated with these scripts.
The preview counts these separately as `legacy or unverified key rows to
reissue`. Already-enrolled devices stay connected. Users need the new key
only to enroll a device or reinstall it.

The changeover runs on an operator machine, from a git checkout of the same
release tag the portal runs (`/auth/health` reports its version), not from
the release bundle: the bundle ships the portal stack only, without
`scripts/term_changeover.sh`, its helpers or the policy stage. On a Linux
filesystem ("Where it runs" below):

```bash
# Once:
git clone https://github.com/Ragnar-Security/Ragnar-Lab-Playground.git ~/lab-playground
# Before every changeover, with the portal's version:
git -C ~/lab-playground fetch --tags
git -C ~/lab-playground checkout --detach v<version>
cd ~/lab-playground
```

1. Export the Canvas gradebook as CSV.
2. Confirm that every real student has a SIS User ID.
3. Copy `scripts/site.env.example` to the untracked `scripts/site.env`.
4. Set `PORTAL_HOST`, `PORTAL_DIR`, `PORTAL_COMPOSE`,
   `PORTAL_APP_CONTAINER`, `HEADSCALE_HOST`, `HEADSCALE_DIR`,
   `HEADSCALE_KEEP_USER`, `HEADSCALE_STAFF`, `EMAIL_DOMAIN`, and
   `REMOTE_BACKUP_DIR`. Set `PORTAL_ROSTER_GID` too when the portal roster's
   group is not `1000` ("The roster's group" below). **On a site with the proxmox backend, also set
   `JUMPBOX_SSH`** (for example `ubuntu@<jumpbox-mgmt-address>`) and check
   that `ssh -o BatchMode=yes <JUMPBOX_SSH> tailscale status --json` works from this
   shell. Stage 4 checks the jumpbox's peers there, and `--apply` refuses
   before stage 1 without it. A cloud-only site needs neither `JUMPBOX_SSH`
   nor `JUMPBOX_PEER_WAIT`.
5. Run the script from the root of that checkout.
6. Confirm that SSH reaches both production hosts.
7. The roster holds at most as many students as the `entry` band of
   `VLAN_BANDS` has tags (100 by default), because each student gets one VLAN
   pair; the script reads `VLAN_BANDS` from `scripts/site.env` (which must
   match the portal's `.env`) and refuses a larger roster before changing anything.
   An administrator whose account came from an earlier roster keeps the account and its
   pair, so each of them leaves room for one student less. The script counts them too.
   It also refuses an account that stays, is on the new roster and has no complete
   pair: give every such account a free pair
   (`docker exec <PORTAL_APP_CONTAINER> python scripts/migrate_add_vlan.py`), or take the
   login out of the export.
8. After a seed,
   `docker exec <PORTAL_APP_CONTAINER> python scripts/export_network_slots.py | python3 scripts/audit_vlan_pairs.py -`
   must print `ok`.
9. Before `--apply`, record the live policy file's hash on the Headscale host:
   `sha256sum <host-policy-file>` (the host path behind `HEADSCALE_POLICY_FILE`). A rollback after
   a run whose stage 4 installed nothing compares against it.

Exported environment variables override `scripts/site.env`. The scripts have
no host, IP, or username defaults; they stop immediately and name a missing
required variable.

### Where it runs

The changeover writes the roster, the Headscale key file and their backups,
all holding live VPN pre-auth keys, as owner-only files. Only a Linux
filesystem enforces those modes, so the operator checkout must be on one: a
Linux host, or WSL with the checkout under the Linux home (for example
`~/lab-playground`), never under `/mnt/c`. `term_changeover.sh` refuses to
start under Git Bash, MSYS or Cygwin, and when the checkout's `data/`, its git
directory or `TMPDIR` is on a Windows-backed filesystem (`9p`, `v9fs`,
`drvfs`, `ntfs`, `fuseblk`, `vfat`, `exfat`; read with `findmnt`, else
`stat -f`). The check is best effort: an unrecognised filesystem type is not
refused, so keep the checkout on the Linux side yourself.

**The path you paste.** The Canvas export itself may stay on a Windows drive: it
is only read. Under WSL you can paste a path like
`C:\Users\<operator>\Downloads\gradebook.csv` out of Explorer; the script
converts a `C:\...` or `C:/...` path to `/mnt/c/...` for you.

**The interpreter.** The script uses the shell's `python3`.

**The SSH keys.** WSL keeps its own `~/.ssh`, separate from Windows, so a new
shell does not trust either host yet. That SSH channel carries every pre-auth
key and the roster, so trust a host key only after comparing its fingerprint
with the one the host itself shows, never whatever key answers first (which
is what `ssh-keyscan >> ~/.ssh/known_hosts` records). On each host's console
(the provider's web console or a local terminal, not over the network):

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

Then, from the operator shell, connect once by hand and answer `yes` only if
the fingerprint `ssh` shows is the same:

```bash
ssh <headscale-host> true
```

If it says `Permission denied (publickey)`, that shell's key is not
authorized yet. Append its `~/.ssh/id_ed25519.pub` to `~/.ssh/authorized_keys` on both
production hosts.

## Commands

Run the read-only inspection first.

```bash
scripts/term_changeover.sh <canvas-export>.csv
```

The dry run is the default.

The script first copies the export into its private temporary directory and
prints the copy's SHA-256 (`roster snapshot: sha256 <hash>`). Every stage,
in both modes, reads that copy, never the export itself: an export edited or
replaced while the run is going cannot change what a later stage does. It
then checks the copy before anything else: real students only (a row with no
SIS User ID is dropped, as Canvas's test student is), logins of letters,
digits, `.`, `_` and `-` only (anything else, such as a space, an `@` or a
line break inside a quoted field, is refused), no login twice, and no
login that is `HEADSCALE_KEEP_USER` or in `HEADSCALE_STAFF` (compared without
case). Those identities never get a student key, so an export that lists one
is refused with `nothing was changed`; remove the row from the export.

The output names counts, not students: it ends up in terminal scrollback and
logs. `--verbose` adds the logins behind the counts.

It reads Headscale and the production portal and writes nothing, on either
host.

It reports these counts:

- Headscale users to remove.
- Headscale users to create.
- Local and production roster files to replace.
- Whitelist rows to delete.
- Whitelist rows to seed.
- Live student machines, with their catalog deployment names but no student
  identifiers. This includes group and King of the Hill machines, even if
  an administrator launched them; it excludes an administrator's own machines.
- Deployments in progress: games marked `deploying`, unexpired VM reservations,
  launches that are not settled, and launches and destroys that run or are not
  confirmed. A deployment may be represented by several of these.
- Old pre-auth keys to expire once the portal holds the new roster.

A real term change needs new keys, and stage 1 issues them only under
`--apply`, so a dry run cannot build the new portal roster yet. Stage 1 then
reports its plan (`would replace keys for all <N> roster users.`), and stages
2-4 report `waits for stage 1's new keys` with what they will do. That holds
whenever stage 1 changes Headscale, including a term where users only depart
and everyone staying already has a key: stage 1 still issues new keys for
every roster user. Stage 2
builds the `<N>`-row roster and replaces both files, stage 3 backs up,
purges, seeds and restarts the portal, and stage 4 previews the policy from
the roster the portal holds now. The run exits 0 and reports pending changes,
never `complete`. If the purge is blocked by live machines, the dry run
reports that instead of asking you to apply. A dry run that finds an error
still exits non-zero: a `students_with_keys.csv` on the Headscale host that is
a directory, a symbolic link or unreadable (only a missing one counts as no
keys yet, as in `--apply`), or a failing policy stage.

Review every count before applying the change. **Before a roster change
that purges the database, destroy all outgoing students' machines through
the portal, including group deployments, and tear down any King of the Hill
deployment.** Wait for deletion to succeed; stopping a VM or deleting its
database row does not release it safely. Re-run the dry run until it reports
zero live student machines.

Keep access to deployment actions blocked at your ingress during the
changeover and let any in-progress deployments finish before applying.
`scripts/list_unsettled.py` in the portal container lists the launches and
destroys that are still open.
Keep the portal application running: the script checks it can read the new
roster before purging. The roster lock does not stop new deployment requests.
If a live machine or deployment in progress blocks the final check, the
database was not purged, but earlier stages may already have changed
Headscale or delivered the roster. Let pending deployments finish and
destroy the remaining machines through the portal. Restore the maintenance
restriction if you lifted it, and re-run `--apply`.

```bash
scripts/term_changeover.sh --apply <canvas-export>.csv
```

Before it changes anything, `--apply` runs the policy stage's preflight,
`scripts/apply_headscale_policy.sh --preflight`. The preflight reads the portal's export. With the
proxmox backend enabled, it also checks that `JUMPBOX_SSH` is set, answers over SSH, and reports
`"BackendState": "Running"` (`[preflight] ... ready: the jumpbox (<JUMPBOX_SSH>) answers and its
Tailscale is Running.`); a cloud-only site prints `Proxmox jumpbox peer check skipped: proxmox
backend not enabled.` A failed preflight ends the run with `The policy stage's preflight failed;
nothing was changed.` before stage 1 runs a single command. It then checks
everything a later stage writes or reads by doing it (`[preflight] Paths the
stages write`): it creates the checkout's `data/` (mode `755`, as on the
portal host) when a fresh checkout has none, creates the private staging
directories and the backup directories on each host and creates and removes
a probe file in each, gives a probe file group `PORTAL_ROSTER_GID` on the
portal host as the delivery will and checks that the file then has it, and
checks that every live file (both rosters, the key file, the Headscale
database) is absent or a regular readable file, and that the key file is
owned by the SSH account. It refuses, again with `nothing was changed`, when
any of that fails: a symlinked `data/`, a live file that is a link or a
directory, an unreadable file, a key file another account owns, a portal host
with no writable `<PORTAL_DIR>/data`, or an SSH account that cannot give a
file group `PORTAL_ROSTER_GID`.

It then takes the roster lock on both hosts (`<HEADSCALE_DIR>/.rotate.lock`
and `<PORTAL_DIR>/data/.rotate.lock`) and holds it until the run ends. Key
rotation takes the same lock ("Rotation lock" below), so a rotation and a
changeover never change the rosters at the same time; one that finds the
other's lock refuses with `nothing was changed` and names its holder. Every
change on either host checks first that this run still holds the lock: the
script's own commands (again just before a roster file is renamed into
place), the Headscale helper before each change it makes, and stage 4's
policy stage before it installs or reloads the policy, restarts Headscale or
records the protected VLANs in the portal. The jumpbox is a third host the
lock does not cover; stage 4's jumpbox install is not checked. Under
the lock it removes the staging files an interrupted run of either tool left
(`data/.changeover/students_merged.*` on both sides, the Headscale host's
`.students_with_keys.*`) and gives the Headscale key file mode `600`, even
when nothing else changes. A dry run reports a key file with another mode
(`key file mode 644: --apply sets it to 600.`) and never reads complete.

Run the dry command again after the apply command.

Every stage must report `nothing to do`.

## Stage order

### 1. Inspect and update Headscale

The script reads the current Headscale users and lists all pre-auth keys
once per inventory. It selects keys by owner user ID and tracks each by
key ID. The list's shortened key values are never used. The protected
`students_with_keys.ids` file binds each issued key's full-value SHA-256
digest to its owner ID, key ID and creation time. A row without a matching
entry for the same key and owner is unverified and is reissued. The
creation time distinguishes a key from an ID reused after restoring a
database backup. If unverified rows are the only change, verified live
rows are kept.

It preserves `HEADSCALE_KEEP_USER`, every comma-separated staff user in
`HEADSCALE_STAFF`, as well as the `tagged-devices` identity and tagged
nodes. The helper identifies tagged nodes by their tags and node IDs,
not by the user that registered them. A tagged student node survives
changeover even if its original user leaves.

Stage 1 has work when a user must go or be created, or when the key file
lacks a roster user's key, holds a key for someone not on the roster, or
holds a key that is unverified or that Headscale no longer accepts. The
preview reports expired keys separately from unverified rows.

It runs this checkout's `scripts/headscale_term_changeover.sh` for changes,
never a copy installed on the Headscale host, and never from a file there.
Each call sends the helper and the roster snapshot over one SSH connection to
a small Python runner on the host. The runner checks the length and SHA-256
of both against the local files' in memory and refuses, with `nothing was
changed`, when either differs; then it puts the helper and the roster into sealed Linux memory files
(`memfd_create`) and runs the helper from there in `HEADSCALE_DIR`, where the
helper writes `students_with_keys.csv`. Stage 1 prints the hash it verified
(`helper: ... sha256 <hash> (verified on the Headscale host)`). Nothing of
this reaches the Headscale host's disk, so even a hard kill of the run leaves
no copy of the helper or the roster behind.

The Headscale host needs Linux and Python 3.8 or later with
`os.memfd_create`. Without it the run refuses before stage 1, with
`nothing was changed`; there is no fallback to a file on disk.

The helper reads the roster by the same rules as the merge tool (a row needs
both a SIS User ID and a SIS Login ID, and a login may appear once), and it
refuses a protected login on the roster itself, so it is safe to run by hand.
Its dry run reports its plan as a count and a SHA-256 of the sorted logins,
for the users it would remove and for those it would create. The script
compares both with its own plan and refuses, with `Headscale plans disagree`
and `nothing was changed`, unless the same users would be removed and
created, not merely the same number of them.

The orchestrator skips that apply call when Headscale already matches.

This skip prevents a second run from rotating working keys.

Before the helper asks Headscale for each key, it records in the owner-only
`<HEADSCALE_DIR>/.changeover-key-journal` the user's ID and the IDs and
creation times of their existing keys. A successful create response
records its key ID and creation time too, never a key value. Comparing
with the baseline also finds keys whose create reply never arrived.
A failed run expires those keys and removes the journal. A run that died
before it could (power loss, `kill -9`, a dropped session) leaves the
journal, and the next `--apply` expires them before it creates any, so a
rerun never leaves two undelivered keys live. A key the live key file holds
was delivered and is kept. A successful run removes the journal once every
key is in the key file. If a journal from before the upgrade names keys
whose delivery cannot be verified, the helper stops rather than risk
expiring a delivered key. After confirming no run holds the roster lock,
save that journal privately and move it out of `HEADSCALE_DIR`. Run the
full changeover, not the helper alone, so it issues verified replacements
and retires the old keys only after the portal holds the replacements.

The helper changes Headscale only under the roster lock. Run by the
changeover it checks the changeover's lock token before each change; run by
hand with `--apply`, it takes `.rotate.lock` itself and removes it at the
end, and refuses while a rotation or changeover holds it.

The runner also refuses, with `nothing was changed`, when it cannot seal the
memory files against changes.

Before a change, the script stops Headscale and copies its SQLite database.

It also backs up the student key CSV and its ID index when present, and
reports an `absent-before:` line for either that was absent.

The script starts Headscale before making roster changes.

It prints `backup: <headscale-host>:<path>` for the database copy, then the
key ID index (`.ids`) and key CSV (`.csv`) in that order. Keep both lines
for rollback, including any `absent-before:` line.

After the change, it reads all users and keys again.

It fails unless the user and key sets match Canvas exactly and Headscale
accepts every key in the key file.

### 2. Build and replace the mounted roster

The script downloads the protected key file to a local temporary directory.

It calls `scripts/build_students_merged.py` with the Canvas export and key file.

The merge tool requires one key for every student.

It also rejects keys that do not belong to the roster.

The script verifies the row count and file hash.

It backs up the local file under `.git/term-changeover-backups/` (the
checkout's git directory, which in a linked worktree lies under the main
repository's `.git/worktrees/`), and the
production file under `REMOTE_BACKUP_DIR`. Each prints `backup: <path>` (the
production one with a `<portal-host>:` prefix), or `absent-before: <path>` when
that file did not exist before.

It then replaces `data/students_merged.csv` locally and on the portal.

Every backup is a new owner-only file `mktemp` creates under a name nobody
can predict, and every new roster is staged in a new owner-only file in the
private `data/.changeover/` directory (mode `700`, excluded by `.gitignore`)
and renamed over the live file only once complete; a failed step removes the
staging file and leaves the live file unchanged. A roster with the right
content and the wrong mode (the local copy must be `0600`, the portal's
`0640`) counts as one to replace: the dry run names the mode, and `--apply`
replaces it.

Production bind-mounts `./data` into `/app/data`.

The mounted CSV is therefore the seed source for the next restart.

The CSV contains live Headscale credentials and protected student records.

It must remain untracked. `.gitignore` excludes it and every other CSV under
`data/`; never force-add a roster, Canvas export, or key file. Transfer and
back it up only through the changeover procedure.

#### The roster's group

The production copy is delivered as mode `0640` with group
`PORTAL_ROSTER_GID` (default `1000`). The app container runs as `appuser`,
uid and gid `1000` (pinned in `Dockerfile.prod`), so the group bit lets it
read the bind-mounted file. `0600` would need the file owned by uid `1000`,
which only root can arrange; a group needs only that the SSH account owns the
file and belongs to the group, or is root. The delivery checks the staged
file's owner, group and mode after `chgrp` and `chmod` (`stat`), not only
that the commands succeeded, and stops before the live file changes when
they are not the SSH account, `PORTAL_ROSTER_GID` and `640`. A live roster
with another group or mode counts as one to replace.

**The group grants every member read access to every student's VPN key, so
it must be a dedicated service group: no account but the one the container
runs as may have it, as primary or supplementary group, apart from the
deployment account that delivers the roster.** On a stock Ubuntu host gid
`1000` is the first human account's own group, which therefore reads the
roster. Check with `getent group <gid>` and `getent passwd | awk -F: '$4 ==
<gid>'`. Either move that account off gid `1000`, or give the roster another
dedicated group: create it (`groupadd --system <name>`), set
`PORTAL_ROSTER_GID` to its gid in `scripts/site.env`, and give the app
container that group as well, with a Compose override for the `vm-automation`
service:

```yaml
services:
  vm-automation:
    group_add:
      - "<gid>"
```

A container's groups are fixed when it is created, so after changing
`group_add` (or the image's user) recreate the service; a restart keeps the
old groups:

```bash
docker compose -f docker-compose.prod.yml -f <override>.yml up -d vm-automation
```

The changeover checks the result before it changes the database (stage 3).

A roster delivered by an older version of these scripts is world-readable
(`0644`). Tighten it once on the portal host; the container reads it either way:

```bash
chgrp <PORTAL_ROSTER_GID> /opt/lab-playground/data/students_merged.csv
chmod 640 /opt/lab-playground/data/students_merged.csv
```

### 3. Purge and seed the production database

The script first compares the live whitelist and the registered student
accounts with the requested roster. It compares the students themselves
(login and SIS User ID) apart from their keys.

An exact whitelist, with every account holding its key, makes this stage a
no-op.

This rule protects students who register after the changeover.

**Same students, new keys: no purge.** When the students and SIS IDs are
unchanged and only keys differ (for example after stage 1 reissued keys
because Headscale stopped accepting one), the portal keeps its accounts, VM
records, lab assignments and King of the Hill history. The script backs up
the database (the same `pre-term-changeover-*.sql` dump as below) and puts
each roster login's new key into both `student_whitelist.headscale_key` and
`users.headscale_key` in one transaction, with the image's
`scripts/update_headscale_keys.py`, as key rotation does. It prints `keys to
update in place: <N> (the students and SIS IDs are unchanged; no purge)` and
verifies the result: `verified: the whitelist and every account hold the
<N>-row roster's keys.` A failed update rolls back and leaves the old keys,
which still work.

A different set of students means the database still represents another
roster. Only then does the script purge and reseed. If it plans a purge,
`--apply` checks for live student machines and deployments in progress
before stage 1 and refuses to change anything if it finds either. It
repeats the check after the backup, immediately before the purge. If a
deployment is still in progress, wait for it to finish, check for live
machines again, and re-run.

The script prints the delete count and seed count.

Before it changes the database either way, the script checks that the
running app container reads the delivered roster as its own user and sees
the bytes delivered (`sha256sum /app/data/students_merged.csv` inside the
`vm-automation` service). A group the container's processes lack ("The
roster's group") stops the run here, before the database changes.

Before the purge, the script creates a MySQL dump under
`REMOTE_BACKUP_DIR`. It prints the dump path as `backup: <portal-host>:<path>`
and accepts the dump only when its last line is mysqldump's `-- Dump
completed` trailer: a dump cut short by a full disk or a broken stream is
refused, with `nothing was purged`. Like `scripts/backup-database.sh`, it
passes `--no-tablespaces`, which the application account (no `PROCESS`
privilege) needs. The term-changeover orchestrator creates its own
`pre-term-changeover-*.sql` dump because the rollback procedure names that
specific snapshot.

The script runs `scripts/purge_roster.sql` after the backup. The purge is one
transaction: it commits all of its deletes together or none of them. A failed
statement or a session that ends before the commit rolls everything back, so a
purge never stops with the accounts gone and the whitelist, with its keys,
still admitting them.

The purge refuses to run while a launch or a destroy is running or not confirmed,
or while a machine of a launch is not settled, and then changes nothing. The
message starts `Duplicate entry 'PURGE REFUSED`, which is how a plain SQL script
says no. Wait until the portal has settled them, and run it again. It needs the
`CREATE TEMPORARY TABLES` right, which an account with all rights on its own
database has.

It verifies that the purge removed all roster-owned rows.

It also verifies that at least one administrator remains.

It compares the administrator VM list before and after the purge.

The script refuses to restart unless the mounted roster hash matches.

It then restarts only the portal application container.

The startup command runs `scripts/init_db.py` before Gunicorn.

The script waits for a healthy container.

It then compares every whitelist login, SIS ID, and Headscale key. An administrator on the
new roster kept the account, so the script stores the new key there too and compares it.

#### Retire the old keys

Once the portal holds the new roster (stage 2's files and stage 3's
whitelist and accounts all verified, or already matching), `--apply` expires
every pre-auth key that Headscale accepted before the run and that is not the
key the roster now carries: each kept student's replaced key, and any other
key a roster user still had. A dry run reports the count (`old keys to
expire once the portal holds the new roster: <N>`) and does not report
completion while any such key remains live.

For a departing user, the helper expires the user's live keys and verifies
expiry before attempting to remove the user. Headscale 0.29.8 deletes the
user's key rows when deletion succeeds. If removal fails, the user remains
with expired keys, the changeover stops without issuing new keys, and a
retry attempts removal again. Continuing users' keys are not expired at
this stage.

For a continuing user, a key is retired only once its replacement works.
The script first reads Headscale and the portal again and stops, expiring
nothing, unless every roster user's key is one Headscale accepts and the portal
roster and database hold those keys; it retires keys only of users whose
key-file key Headscale accepts. On the Headscale host the helper checks the
same again for each user before it expires anything.

Only key IDs leave the workstation: the helper, run the same verified way as
in stage 1, looks each one up on the Headscale host and never expires a key
the live key file holds. The helper reads the live key file with one strict
parser on every path; a file it cannot read (a link, a directory, an
unreadable file, a line that is not `login,email,key`) stops the run. The
run ends `verified: the <N> old key(s) live before this run no longer
work.` If an expiry fails, the run stops and names
the key IDs that still work; rerun `--apply`, which expires them.

Both tools use `preauthkeys expire --id <key-id>` after checking that the
listed owner matches the user ID. Expiry does not put key values on a
command line or in the output.

#### Backup retention

Backups containing secrets carry a retention reminder: the Headscale
database and key CSV, both roster copies and the MySQL dump hold the keys
that were live when they were taken. Expiring the old keys stops new
registrations with them, but a backup restored over the live files brings
them back, and until `KEY_DAYS` pass a copy of a backup is a working
credential for every student in it. They are owner-only (`0600`, in `0700`
directories), and nothing deletes them automatically: keep them as long as a
rollback may need them, then delete them. Keep and delete each key CSV
backup with its corresponding ID index backup. Once `KEY_DAYS` (for example
`150d`) have passed since a run, its backups hold no working key. On each
host, list what is older and delete it:

```bash
find <REMOTE_BACKUP_DIR> -maxdepth 1 -type f \( -name 'headscale-db-*' -o -name 'headscale-keys-*' \
  -o -name 'students_merged-*' -o -name 'pre-term-changeover-*' \) -mtime +150 -print
find <REMOTE_BACKUP_DIR> -maxdepth 1 -type f \( -name 'headscale-db-*' -o -name 'headscale-keys-*' \
  -o -name 'students_merged-*' -o -name 'pre-term-changeover-*' \) -mtime +150 -delete
```

In the operator checkout, the same for the local roster copies:

```bash
find "$(git rev-parse --absolute-git-dir)/term-changeover-backups" -mindepth 1 -maxdepth 1 \
  -type d -mtime +150 -exec rm -r -- {} +
```

### 4. Apply the Headscale policy

The script runs `scripts/apply_headscale_policy.sh --apply` (`docs/CLOUD_BACKENDS.md`, "Apply the
Headscale policy") against the roster stage 3 just seeded. It renders the per-student policy from the
portal, checks it inside the Headscale container, and backs up the current policy file. The backup is
printed as `backup: <HEADSCALE_HOST>:<policy-file>.<YYYYmmddTHHMMSSZ>`; record that line. It then
installs the new file atomically, signals Headscale to reload it, and reads it back.

With the proxmox backend, it then checks that the jumpbox lists every roster device as a peer. If
any is missing, it restarts Headscale once and checks again. It must end with `verified: the jumpbox
lists every roster device as a peer.` If a device is still missing, the stage fails, and no student
can reach a lab until that is fixed. Headscale v0.27.1 has left the jumpbox peerless after a reload.
Without the proxmox backend it prints the skip line instead.

The dry run of this stage renders the policy from the roster the portal holds *now*. Before an
apply that is the outgoing roster, so its diff is not the final one.

## Four failure traps

### Trap 1: A database purge is not a roster change

`init_db.py` reads `data/students_merged.csv` during every container start.

An empty whitelist causes the import again.

An old CSV once restored every previous-term student after a purge.

The script replaces and verifies the CSV before any restart.

### Trap 2: A second Headscale run can remove new students

A broad removal list included the incoming students during the first design.

The helper now excludes every incoming login from removal.

The orchestrator also skips the helper apply when users and keys already match.

Together, these rules make a completed second run a no-op.

### Trap 3: Headscale cannot delete a user with nodes

Headscale rejects `users destroy` while that user owns a node.

The helper deletes each departing user's nodes first.

The orchestrator reads the final user set after the helper exits.

A successful exit without the correct state still fails verification.

### Trap 4: Staff users look like old students

A removal list based only on the incoming roster also includes staff and
infrastructure users.

The helper protects `HEADSCALE_STAFF` and `HEADSCALE_KEEP_USER`.

The orchestrator independently checks the helper's plan: the same users to
remove and to create, not only the same counts.

Stop if those plans disagree.

## Re-run safety

A completed dry run reports zero removals and zero creations.

It reports no roster file replacements.

It reports zero whitelist deletions and zero whitelist seeds.

It ends with `Changeover complete. Every stage has nothing to do.` With the
proxmox backend that also needs stage 4 to report `nothing to do on the
jumpbox` and `nothing to do in the portal` (the portal already records the
protected VLANs, read without changing them); a jumpbox it could not compare
(`JUMPBOX_SSH` unset) never counts as done. The portal's record is read with
the portal image's own `scripts/record_protected_vlans.py --show`, so upgrade
the portal to this release before the dry run: against an older portal stage
4 prints `not checked: the protected VLANs the portal records` and the
changeover never reads complete.

Do not use `--apply` unless the dry run reports expected changes.

A second completed apply also skips every destructive stage.

## Rollback

Use only the lines printed by the failed apply run. Replace each angle-bracket placeholder below with the corresponding value from `scripts/site.env`.

Every file a stage replaces is reported in exactly one of two forms:

- `backup: <path>`: the old file was copied to `<path>`. Rollback copies it back.
- `absent-before: <path>`: there was no old file at `<path>`. Rollback deletes the file the stage
  created there.

A remote path carries a `<host>:` prefix. Restore what the stages that ran changed, and nothing else:

- Stage 1: the Headscale database (`backup:`) and the key file (`backup:` or `absent-before:`).
- Stage 2: the local and the production roster file (each `backup:` or `absent-before:`).
- Stage 3: the MySQL dump (`backup:`).
- Stage 4: the policy file (`backup: <headscale-host>:<host-policy-file>.<YYYYmmddTHHMMSSZ>`).

A stage that printed neither line for a file did not change it, provided the run ended by
reporting its own result (an `ERROR:` line or the closing summary).

**A dropped session means the result is unknown, not unchanged.** When the SSH connection, the
terminal or the run itself was cut off (a network drop, a closed laptop, `kill`), a step may have
finished on its host after the last line you saw, and its `backup:` line may never have reached
you. Do not restore from what the output shows. Find out first:

1. Run the dry run with the *incoming* export. Each stage that reports `nothing to do` finished;
   the others report what is left. Usually the simplest recovery is to finish forward with
   `--apply` (below), which skips the finished stages.
2. On the Headscale host, compare the live policy file with the hash recorded before the changeover
   ("Before you start"): `sha256sum <host-policy-file>`. A different hash means stage 4 installed
   the new policy; its backup is the newest `<host-policy-file>.<YYYYmmddTHHMMSSZ>` beside it.
3. Every backup a run made carries the run's stamp (`<YYYYmmdd-HHMMSS>`) in its name, so a missing
   `backup:` line is found by listing them: `ls -l <REMOTE_BACKUP_DIR>/*-<stamp>.*` on each host
   (`headscale-db-`, `headscale-keys-`, `students_merged-`, `pre-term-changeover-`), and
   `.git/term-changeover-backups/<stamp>.*` in the operator checkout. A file that existed before
   the run and has no backup with that stamp was not replaced.
4. The purge is one transaction. If the portal still has its student accounts
   (`SELECT COUNT(*) FROM users WHERE is_admin = 0`), it did not happen.

The Headscale database and the policy file must go back **together, while Headscale is
stopped**. Headscale checks that every user the policy names exists. Starting the outgoing database
under the incoming policy, or the reverse, can fail to start, and a re-render from the portal needs
Headscale running. So the order is:

1. Headscale, as one set: the database, the key ID index and CSV, and the policy file.
2. The roster files.
3. MySQL, only if stage 3 purged or seeded.
4. The checks.

After the restore, the dry run with the *outgoing* term's export must report stages 1-3
`nothing to do` if the restored key CSV had an index. If the index was absent, the
preview reports those legacy rows as unverified. The rollback itself does not
reissue or expire them.

If you instead finish the changeover forward, fix the cause (for example `JUMPBOX_SSH`) and run
`--apply` again with the *incoming* export. A completed stage is a no-op on a re-run. The dry run
with the incoming export must then report every stage, including stage 4, `nothing to do`.

### Undo one file

Paste this function into the shell on each host you restore on. `undo_file check` only validates
a line; `undo_file apply` validates it the same way and then puts the backup back, or deletes a
file that was absent before. It writes the backup's content into a new file `mktemp` creates
(owner-only, under a name nobody can create first) beside the live file, gives that file the live
file's group and mode, and renames it over the live file; if any step fails it removes the new
file and the live file is unchanged. An empty
line is a file its stage did not print, and is left alone. Give the live file as an absolute
path, and the host exactly as the script printed it: a line printed with a `<host>:` prefix needs
that host, and a local line (the operator checkout's roster) needs none. It refuses, changing
nothing, when the mode is not exactly `check` or `apply`, when the line's host is not the one
given, when an `absent-before:` path is not the live file, or when a `backup:` line's backup or
live file is missing. A missing live file behind a `backup:` line means something else changed it:
stop and find out what before restoring.

```bash
undo_file() {   # undo_file check|apply '<printed line>' <live-file> [<host>]
    local mode="$1" line="$2" live="$3" host="${4:-}" path
    [[ "$mode" == check || "$mode" == apply ]] \
        || { echo "undo_file: the mode must be check or apply, not '$mode'" >&2; return 1; }
    [[ "$live" == /* ]] || { echo "undo_file: $live is not an absolute path" >&2; return 1; }
    case "$line" in
        "") return 0 ;;
        "backup: "*) path="${line#backup: }" ;;
        "absent-before: "*) path="${line#absent-before: }" ;;
        *) echo "undo_file: not a backup: or absent-before: line: $line" >&2; return 1 ;;
    esac
    if [[ -n "$host" ]]; then
        [[ "$path" == "$host:/"* ]] || { echo "undo_file: $path is not on $host" >&2; return 1; }
        path="${path#"$host:"}"
    else
        [[ "$path" == /* ]] || { echo "undo_file: $path names a host; give it" >&2; return 1; }
    fi
    if [[ "$line" == "absent-before: "* ]]; then
        [[ "$path" == "$live" ]] || { echo "undo_file: $path is not $live" >&2; return 1; }
        [[ "$mode" == check ]] || rm -f -- "$live"
    else
        [[ -f "$path" ]] || { echo "undo_file: no backup at $path" >&2; return 1; }
        [[ -f "$live" ]] || { echo "undo_file: no live file at $live to restore over" >&2; return 1; }
        [[ "$mode" == check ]] && return 0
        local staged
        staged="$(umask 077 && mktemp "$(dirname -- "$live")/.undo.XXXXXXXXXX")" || return 1
        cat -- "$path" > "$staged" && chgrp --reference="$live" -- "$staged" \
            && chmod --reference="$live" -- "$staged" && mv -f -- "$staged" "$live" \
            || { rm -f -- "$staged"; return 1; }
    fi
}
```

### Restore Headscale: database, key file and policy together

On the Headscale host, in `<headscale-dir>`. Check every line first; nothing is changed until
all checks pass. Restore the database, key index and CSV from the **same backup run**,
with the index before the CSV. Restoring only the database can reuse key IDs while
the other files still describe the newer database. If the index was absent, its
`absent-before:` line removes it. Then stop Headscale, undo
the stage 1 and stage 4 files, and start it, as one chain:
the first command that fails stops the rest, so Headscale never starts with a mixed set. Leave a
line empty if its stage printed none. `<host-policy-file>` is the stage 4 `backup:` path without its
`.<stamp>` suffix.

```bash
ssh <headscale-host>
cd <headscale-dir>
DB_LINE='<stage 1 database line>'; INDEX_LINE='<stage 1 key ID index line>'
KEYS_LINE='<stage 1 key CSV line>'; POLICY_LINE='<stage 4 line>'
undo_file check "$DB_LINE" <headscale-dir>/headscale/data/db.sqlite <headscale-host> \
  && undo_file check "$INDEX_LINE" <headscale-dir>/students_with_keys.ids <headscale-host> \
  && undo_file check "$KEYS_LINE" <headscale-dir>/students_with_keys.csv <headscale-host> \
  && undo_file check "$POLICY_LINE" <host-policy-file> <headscale-host> && echo lines-ok
docker compose stop headscale \
  && undo_file apply "$DB_LINE" <headscale-dir>/headscale/data/db.sqlite <headscale-host> \
  && undo_file apply "$INDEX_LINE" <headscale-dir>/students_with_keys.ids <headscale-host> \
  && undo_file apply "$KEYS_LINE" <headscale-dir>/students_with_keys.csv <headscale-host> \
  && undo_file apply "$POLICY_LINE" <host-policy-file> <headscale-host> \
  && { test ! -e <headscale-dir>/students_with_keys.csv || chmod 600 <headscale-dir>/students_with_keys.csv; } \
  && docker compose start headscale \
  && docker compose exec -T headscale headscale policy check --file <policy-file> \
  && docker compose exec -T headscale headscale users list \
  && echo restored
```

Stop if `lines-ok` is missing: nothing has been changed yet. Stop if `restored` is missing: the
command that failed is the last one that printed an error, Headscale is still stopped, and the files
before it in the chain are already restored; fix the cause and run the chain again (an undone file
is undone again harmlessly). The restored database brings back the outgoing term's keys as they were before the run, unexpired.
`<policy-file>` is
`HEADSCALE_POLICY_FILE`, the path inside the container. If stage 4 printed no `backup:` line, it
installed nothing. Check that the live policy file is the one recorded before the changeover
("Before you start"): `sha256sum <host-policy-file>` must match. If it does not match, stop and
find out why before restoring anything else.

Read the user list after the start. Confirm that the configured infrastructure and staff users
still exist and that expected infrastructure node IDs and tags are present. If Headscale does
not start, read `docker compose logs headscale`:
a user the policy names but the database lacks means the set is mixed. Undo the line that belongs
with the other one, and start it again.

### Restore the roster files

Restore the production CSV before restarting the portal. An undone `backup:` keeps the live file's
mode `0640` and group `PORTAL_ROSTER_GID`.

```bash
ssh <portal-host>
LINE='<stage 2 production roster line>'
undo_file check "$LINE" /opt/lab-playground/data/students_merged.csv <portal-host> \
  && undo_file apply "$LINE" /opt/lab-playground/data/students_merged.csv <portal-host>
```

In the operator checkout, the same for the local CSV, with no host:

```bash
LINE='<stage 2 local roster line>'
undo_file check "$LINE" "$PWD/data/students_merged.csv" && undo_file apply "$LINE" "$PWD/data/students_merged.csv"
```

Keep the restored roster and key set untracked.

### Restore MySQL

Restore the dump only when the purge or seed was wrong. `<dump>` is the stage 3 `backup:` path
without its `<portal-host>:` prefix. The password reaches `mysql` through `MYSQL_PWD` inside the
container, never on a command line, where other accounts on the host could read it. The chain checks
the dump's completion trailer first and restarts the portal only after the restore succeeded.

```bash
ssh <portal-host>
cd /opt/lab-playground
tail -n 1 <dump> | grep -q '^-- Dump completed' \
  && docker compose -f docker-compose.prod.yml exec -T db sh -c \
    'export MYSQL_PWD="$MYSQL_PASSWORD"; exec mysql -u"$MYSQL_USER" "$MYSQL_DATABASE"' \
    < <dump> \
  && docker compose -f docker-compose.prod.yml restart vm-automation \
  && echo restored
```

Stop if `restored` is missing; a missing trailer means the dump is incomplete and nothing was
restored. Wait for the portal health check.

If your Proxmox token uses per-VMID grants, a dump can move the VMID counter back to VMIDs whose
grants were removed. Deploys fail with HTTP 403 until you run
[Restore the per-VMID ACLs](STAGING.md#stop-start-reset-remove) again. Substitute the production
token user, role and `VMID_RANGE`. Check the entire range for guests that the portal does not own.
If any guest belongs to another service or you cannot verify its owner, stop before granting access.

### Check the restored state

Run the dry command with the restored term export. Stages 1-3 must report
`nothing to do` if the restored key CSV had an index; otherwise expect the
legacy-row reissue preview.

With the proxmox backend, check the jumpbox's peers against the restored roster. Run
`scripts/headscale_peer_watchdog.sh` once: it reads the restored portal and logs `ok`, or it
restarts Headscale once and logs `recovered`. Do not run `scripts/apply_headscale_policy.sh
--apply` here. It renders this release's policy, and a rollback is usually back to the previous
release's policy (run that release's apply script, from its checkout, if the policy must be
re-rendered).

## Mid-term or end-of-term key rotation

Each student's reusable Headscale pre-auth key stays valid for `KEY_DAYS`.
A leaked key lets anyone join the tailnet as that student until it expires.
Rotate the keys at the end of a semester, or mid-term after a suspected
leak, without changing the roster:

```bash
scripts/rotate_headscale_keys.sh                          # dry run: the plan only
scripts/rotate_headscale_keys.sh --apply --only <login>   # try one account first
scripts/rotate_headscale_keys.sh --apply                  # asks you to type 'rotate'
scripts/rotate_headscale_keys.sh --apply --yes            # unattended
scripts/rotate_headscale_keys.sh --apply --yes --allow-partial      # see "Partial rotation"
scripts/rotate_headscale_keys.sh --apply --yes --break-stale-lock   # see "Rotation lock"
```

Upgrade Headscale to 0.29.8 or a later 0.29.x before rotating keys. The script
refuses older versions and 0.30 or later before taking locks.

It needs `PORTAL_HOST`, `PORTAL_DIR`, `PORTAL_COMPOSE`, `HEADSCALE_HOST`,
`HEADSCALE_DIR`, `HEADSCALE_KEEP_USER`, `HEADSCALE_STAFF`, `KEY_DAYS`, and
`REMOTE_BACKUP_DIR`, and stops before contacting a host when one is unset.
It reads `PORTAL_ROSTER_GID` too ("The roster's group"; default `1000`).
`--apply` without `--yes` asks for confirmation at the terminal and refuses
when there is no terminal.

The roster is the portal's mounted `data/students_merged.csv`. Logins in
`HEADSCALE_KEEP_USER` and `HEADSCALE_STAFF` are never rotated, even when they
appear in that file. `--only` limits the run to the listed logins and refuses
a login that is not on the roster or is protected.

The dry run prints the students, their count of active keys, and the checks
below. It shows no key value and changes nothing. It fails, as `--apply`
would, when a student has no Headscale user or the running portal container
lacks `scripts/update_headscale_keys.py`.

`--apply` works in this order:

1. Create one new reusable key per student on Headscale, expiring in `KEY_DAYS`.
2. Back up the Headscale host's `students_with_keys.csv` and
   `students_with_keys.ids` together under `REMOTE_BACKUP_DIR`, then replace
   them with owner-only (`0600`) files. The ID index records the full-key
   digest, owner ID, key ID and creation time. It is published first and
   still identifies rows in the previous CSV until the new CSV is in place.
3. Write the new `data/students_merged.csv` locally, mode `0600`.
4. Back up the portal's roster file to
   `REMOTE_BACKUP_DIR/students_merged-pre-rotation-<stamp>-<pid>-<random>.csv`,
   then replace it the same way as the term changeover: staged in a new
   `mktemp` file in the private `data/.changeover/`, its SHA-256 checked, its
   group and mode set to `PORTAL_ROSTER_GID` and `0640` and checked, then
   renamed over the live file.
5. Store the new keys in both `student_whitelist.headscale_key` and
   `users.headscale_key`, in one transaction, by running
   `scripts/update_headscale_keys.py` in the `vm-automation` container.
6. Expire the keys that were active before step 1, chosen by their ID.

Step 5 is not optional. The **vpn** page shows the key from the database, and
`init_db.py` reads the CSV only while the whitelist is empty, so a new CSV
alone would leave students looking at a key that step 6 is about to expire.

Backups with live keys carry the changeover's retention reminder ("Backup
retention" above). If undoing the key-file replacement before any expiry,
use the `backup:` or `absent-before:` lines for the index and CSV from the
same rotation. Check both lines with `undo_file`, then restore the index
first and the CSV second. After expiry, restoring files alone cannot
reactivate the old keys; fix the cause and rotate forward.

Old keys are expired last because a failure at any earlier step must leave
every student with a key that works. If the database update fails, the
script stops with a non-zero exit, and no key is expired. Fix the cause and
run `--apply` again: each run issues fresh keys and expires every key that
was active before it, including keys from a failed run.

Expiring a pre-auth key stops new registrations with it. It does not
disconnect a device that is already registered. A student needs the new key
only to add a device or reinstall, and the portal already shows it.

The key values travel only over SSH standard input and output. They never
appear in command arguments on the workstation or in the script's output: a
failed key creation is reported by login and exit status without Headscale's
own output, which can carry the new key, and a failed expiry by the key's ID.
Keep the regenerated `data/students_merged.csv` untracked, as always.

Before step 1, under the lock, the run removes the staging files an
interrupted run of either tool left on the workstation and on both hosts.

### Partial rotation

A student on the roster but absent from the portal database keeps the old
key, because expiring it would leave them with no key the portal can show.
That old key is still a live credential, so the run exits non-zero after
expiring the other students' old keys, and names the affected logins (never
keys). Add those students to the portal and re-run
`--apply --only <logins>`, or pass `--allow-partial` to accept the gap and
exit 0; the summary still names them.

### Rotation lock

`--apply` takes an exclusive lock on both hosts before it reads the roster and
holds it until the old keys are expired:
`HEADSCALE_DIR/.rotate.lock` on the Headscale host and
`PORTAL_DIR/data/.rotate.lock` on the portal. The term changeover's `--apply`
takes the same lock, so neither runs while the other changes the rosters.
Each is a directory created with
`mkdir`, which is atomic, holding an `owner` file with the operator, workstation,
pid, start time, and a random token. A second rotation or a changeover refuses
to start and names the holder. Every later step checks that the token is still
its own, so a run whose lock was taken over stops instead of interleaving. The
locks are removed when the run ends, whether it succeeded or failed. The dry
run takes no lock.

A run killed outright (power loss, `kill -9`) leaves its lock behind. Once the
lock directory is more than 6 hours old, measured on that host,
`--break-stale-lock` replaces it and prints whose lock it broke; it never breaks
a younger lock. Breaking it is atomic: the stale lock is renamed aside under
a name only this run uses, checked to be the stale lock it saw (same owner,
still stale) and not one another run took meanwhile (which is put back), and
the new lock is checked to hold this run's token. Each key creation, expiry
and key-file replacement on the Headscale host checks the token again first.
To retry sooner, confirm that no rotation or changeover is running and
remove the directory by hand.

## Human decisions

Review the generated credential file, keep it untracked, and store any
off-host copy in an approved secret or backup system.

Review `templates.yaml` when the next term uses different lab groups.

Archive an old group outside Git instead of retaining site-specific
definitions in tracked files.

Decide separately whether deployment-specific jumpbox VM labels need
renaming. Do not delete a VM or template during a roster changeover.
