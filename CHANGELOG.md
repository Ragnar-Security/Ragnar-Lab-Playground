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

The portal has a new website, and launching or destroying a lab is a job that
runs on the server and shows its steps. Labs can be placed on more than one
backend in an order you choose. Upgrading needs two migrations, and the HTTP
API has breaking changes.

### Added

- A new website, dark only. Every page has its own address: launch, My labs,
  VPN and King of the Hill, and for staff all labs, people, groups, lab access
  and settings. It works on a phone, with the keyboard and with a screen reader, and
  it loads nothing from other sites: Bootstrap, Cytoscape and Google Fonts are
  gone, and the fonts come with the portal. `docs/FRONTEND.md` says how to reuse
  the styles.
- Launching and destroying show their real steps on My labs. They go on when you
  close the page, switch to another device or the portal restarts. A launch that
  failed says which step and why, offers "Try again" and copies a report. What
  the portal cannot tell yet is "not confirmed", and it finds out by itself. A
  missing answer is shown as a connection problem, never as a failure, and
  nothing is sent a second time.
- Each lab shows its network path: you, a router if there is one, and the
  machines. A line is drawn only where the portal knows there is a connection.
- A first command for each machine, ready to copy, built from what the lab
  catalog says. Two optional keys of a machine: `connect` (`protocol` `ssh`,
  `rdp`, `http`, `https` or `none`, `port`, `username`) and `start_here`, one
  line that replaces the command, for example `nmap -Pn {address}`. Without
  facts the page shows the address only; nothing is guessed. A value that
  cannot be used is reported as a catalog error. Remote Desktop labs offer the
  `.rdp` file and a help dialog.
- Staff pages. **All labs** shows every lab machine of everybody, on every
  server. It filters by owner, lab, host, node and backend, extends and destroys
  several machines at once, lists deleted machines and the jobs of everybody, and has "Not settled" with "Clear". **People** changes
  roles and states and makes reset links. **Lab access** sets who may launch
  each lab.
  **Settings** shows where labs run, sends test alerts and lists catalog
  problems.
- `deploy_order` in the lab catalog: an ordered list of backends (Proxmox, AWS,
  Google Cloud) with optional thresholds, `max_memory_percent` for Proxmox and
  `max_vms` for each. A lab lands as a whole on the first backend that answers
  and has room. It can be set for all labs or for one group. A catalog without
  it behaves as before. See "Deploy order" in `docs/CLOUD_BACKENDS.md`.
- When a backend is down, new labs go to the next one in the order, or wait for
  it with `on_unavailable: stop`. Staff get one alert when it goes down and one
  when it is back.
- A student whose lab is on a backend that is down can start one replacement
  on another backend. The old lab is deleted when its backend is back, but only
  if it is provably that lab.
- A launch whose outcome is unknown, on Proxmox or a cloud, keeps its VMID,
  memory, networks and place under `max_vms` and the cap until the machine is
  found and removed, or the backend shows that the launch has ended and left
  none. Until then its owner cannot start another lab. The **all labs** page lists
  these launches, and staff get an alert about one that is still open after an
  hour. What the portal cannot prove is left to staff, who can clear it. See "A
  launch nobody confirmed" in `docs/CLOUD_BACKENDS.md`.
- `ACCESS_NOTE_PROXMOX`, `ACCESS_NOTE_AWS` and `ACCESS_NOTE_GCP` show a line of
  text on the labs of that backend on My labs.
- `SUPPORT_CONTACT` tells people whom to ask for help, on the sign-in,
  registration and password pages and under a launch that did not work.
- `scripts/list_unsettled.py` lists the launches and destroys that still run or
  are not confirmed, and games that are being deployed, before an image change.
- A reset link for another account than the one a browser is signed in as says
  who is signed in, and offers to sign out.

### Changed

- Students no longer see the VMID, node or VM name of a machine on the pages.
- Room for all machines of a lab is now reserved together, before the first one
  is created. A lab that does not fit as a whole creates nothing.
- A Proxmox launch waits up to a minute for Proxmox to confirm the start. Without
  that, the machine says "start requested" and the lab is kept; a lab with a
  start order still fails. A start request that got no answer is no longer a
  failed launch either, and the machine may be off.
- A destroy that gets no answer is tried again after 5, 15 and 30 seconds. Then
  the job ends as not confirmed, and the lab stays listed.
- After an internal error of Proxmox (500) during a launch, the owner usually
  waits 15 to 30 minutes before another try, because the clone may have begun.
- In the first minute after a launch, a Proxmox machine that the inventory does
  not show as running is asked itself. Until the answer is there, My labs says
  "unknown" for it.
- The portal no longer deletes a Proxmox machine because of its name or VMID. A
  launch, a failed launch, the deletion of a group and the end, reset or redeploy
  of a King of the Hill game leave every machine without a record alone. Only a
  machine that is provably the one a noted launch created gets a cleanup record
  and is removed. This also protects the machines of another portal on the same
  cluster. For any other machine with such a name, staff get an alert with its
  name, VMID and node. A launch that needs the name answers 409 "Another lab
  already uses the machine name" and changes nothing. The orphan reaper works as
  before.
- A group or a King of the Hill game cannot be deleted, and the VLANs of a group
  cannot be changed, while the outcome of one of its launches is unknown. A game
  also cannot be deployed, redeployed, reset or deleted while a machine with its
  name that the portal has no record of is on one of its VLANs, or while Proxmox
  does not answer. The answer names the machine and the VLAN, and says what to
  do.
- Force reset of a King of the Hill game is refused while its deploy still runs,
  and as long as one of its machines is not confirmed gone.
- A Proxmox clone carries its end time and its deployment in its notes from the
  start, not only once it is finished.
- King of the Hill: the map is columns from the outside to the inside, with the
  hosts that lead further. The page says "live" only while events arrive, and
  shows when it was last seen otherwise. Flag values and team tokens on the staff
  page are hidden until you press "show".
- A machine with `mask_ip: true` now also has no address in a game.
- AWS lab machines require IMDSv2 session tokens for their metadata.
- The catalog refuses a key that is written twice in one mapping. The portal log
  names both lines.
- In production, the portal gives up a database statement after 75 seconds.

### Fixed

- A Proxmox machine that appears after the portal was restarted, or after an
  answer was lost, is found and removed if it is provably that launch's. Before,
  it kept running without a record if its clone was cut off before the portal had
  written its notes.
- The reason why a Proxmox clone or container failed is shown again. Before, the
  message was always "Unknown error".
- An empty `ADMIN_LOGIN_ID` means `admin`. Before, a new installation got an
  administrator with an empty login, which could not sign in.

### Security

- Every page carries a Content-Security-Policy that allows only the portal
  itself: no script, style or font from another site, and no inline script or
  style.
- Pages and JSON answers of a signed-in person are not stored by browsers or
  proxies.
- Players and spectators of a game read less: the state and the events no longer
  carry VLAN tags, internal numbers, services or scoring values, and the
  addresses of a machine with `mask_ip: true` are left out.
- `/templates` requires signing in, and `/time-remaining` and
  `/api/vms/<vmid>` no longer tell which numbers exist.

### Breaking changes to the HTTP API

Scripts and other clients of the portal need changes; its own pages do not.

- `GET /list` is removed. Use `GET /api/labs` for running labs and
  `GET /api/jobs` for what the portal is doing (`?scope=all` for
  administrators). Open pages of the old website stop working until reloaded.
- `POST /create` answers 202 with a `job` while the launch runs, and 200 once it
  has ended; `success` is false, with `error`, for a job that failed or is not
  confirmed. A `request_key` (32 lowercase hex digits) makes a repeated request
  find its first launch. A browser, which sends `Origin` or `Sec-Fetch-Site`,
  has to send one: without it the answer is 409, "This page is from before an
  update. Reload it.", and nothing starts. Other clients may leave it out.
- `POST /destroy` and `POST /extend` take one field, `launch`, the key from
  `GET /api/labs`, instead of `deployment_group`, `student_name`,
  `deployment_scope`, `group_id` and `vmids`. Without it they answer 400; a
  launch that is gone, unknown or not yours answers 404. `/destroy` answers with
  a job.
- `POST /admin/bulk-destroy` and `POST /admin/bulk-extend` take
  `{"machines": [{"id", "vmid", "launch"}, ...]}` instead of `vm_ids`;
  `GET /admin/vms` gives all three for each machine. If one of them is gone they
  answer 409 with the present list in `vms`, and do nothing. `bulk-destroy`
  answers with a job instead of `destroyed`, `errors` and `message`.
- `POST /create`, `/destroy` and `/admin/bulk-destroy` answer 500 with `job_id`
  and no `error` when the work has begun but its state cannot be shown: nothing
  was refused; look at `GET /api/jobs`.
- `POST /admin/assignments`, `DELETE /admin/assignments/<id>`,
  `POST /admin/assignments/bulk` and `POST /admin/assignments/clear` are
  removed. `PUT /admin/assignments/lab` replaces the whole list of one lab
  (`lab`, `expected`, `assigned`, `open_to_everyone`) and answers 409 if the list
  changed meanwhile. `GET /admin/assignments` stays.
- `GET /templates` answers 401 without a session.
- `GET /time-remaining` and `GET /api/vms/<vmid>` answer 404 for a machine that
  is not yours, as for one that does not exist; before, 403. For a student of a
  lab with a `deploy_order`, `/api/vms` and `/api/vms/<vmid>` give `null` for the
  node, backend and the other fields of the place. A student never reads what a
  failed launch has left: it answers 404 like an unknown number.
- `GET /koth/api/state` and the `scan` event of the stream have a new shape:
  `game`, `teams`, `scores`, `networks`, `boxes` (with `networks`, `addresses`,
  `masked`, `claim_path`) and `hidden`. Staff read the rest from
  `GET /koth/api/games/current`. The stream also sends `ping` events.
- Right after the portal starts, requests that change a lab answer 503 until it
  knows what the last process was working on: `/create`, `/destroy`, `/extend`,
  bulk destroy and bulk extend, clearing a launch, deleting a group, applying a
  groups file, and deploy, redeploy, end, cleanup, force reset and deletion of a
  game.
- `POST /auth/reset-password` and `/auth/reset-password/link` also answer
  `signed_in_as`, the login this browser is signed in as, or `null`.
- New: `POST /api/jobs/<id>/dismiss` and, for administrators,
  `GET /admin/deploy-order` and `POST /admin/unsettled/<deployment_id>/clear`.

### Upgrade notes

Do these in this order. Only the portal container is replaced. The catalog has
new optional keys; there is no new required setting. Every command is plain
`docker compose`: name your Compose files in `COMPOSE_FILE` in `.env` first
("Which Compose files" in `docs/PRODUCTION_DEPLOYMENT.md`, which also has the
whole sequence for a site with Google Cloud only).

1. **Drain, before you stop the old portal.** Let it finish the cleanup of failed
   launches: the notes of their machines do not yet say which launch made them,
   so the new version leaves them alone, removes their records and sends the
   alert "VM ... is another machine now"; remove such a machine in Proxmox. Close
   the portal to new requests with `docker compose stop caddy` (with a proxy of
   your own, block every request that changes something). Requests that are under
   way go on. Run this until every count is 0, and wait two more minutes for
   destroys that are under way:

   ```bash
   docker compose exec -T db sh -c \
     'MYSQL_PWD="$MYSQL_PASSWORD" exec mysql -u"$MYSQL_USER" "$MYSQL_DATABASE"' <<'SQL'
   SELECT 'vmid reservations' AS still_open, COUNT(*) AS n
     FROM vmid_reservations WHERE expires_at > UNIX_TIMESTAMP()
   UNION ALL SELECT 'node memory reservations', COUNT(*)
     FROM node_memory_reservations WHERE expires_at > UNIX_TIMESTAMP()
   UNION ALL SELECT 'games being deployed', COUNT(*)
     FROM koth_games WHERE status = 'deploying';
   SQL
   ```

   Then `docker compose stop vm-automation` and run the query once more. A count
   above 0: `docker compose start vm-automation`, wait, and drain again.
2. **Migrate.** Build or pull the new image and run both migrations from it,
   even if you will not use `deploy_order`:

   ```bash
   (
     set -e
     for migration in migrate_add_deploy_order.py migrate_add_lab_jobs.py; do
       docker compose run --rm -T vm-automation python scripts/$migration
     done
     echo "migrations: ok"
   )
   ```

   They add columns to `vm_records` and the tables `backend_health`,
   `deploy_order_events`, `launch_claims`, `lab_jobs` and `lab_job_steps`. The
   previous release ignores all of them. The portal refuses to start while a
   column is missing, and names the migration. Then update the checkout on the operator
   host: the new `term_changeover.sh` needs these tables, and `purge_roster.sql`
   needs the `CREATE TEMPORARY TABLES` right.
3. **Grant the Proxmox privileges** before you start the new portal (a site
   without the Proxmox backend skips this): `Sys.Audit` on every node that runs
   labs, and `VM.Audit` on the VMIDs of the labs, also of those without a machine
   (grant it on `/vms`). Check every node, and `VM.Audit` on a number in the
   range that no machine has (`docs/PRODUCTION_DEPLOYMENT.md`). Without
   `VM.Audit` the portal no longer takes a machine for gone and keeps its record.
4. **Start the new image.** First check the catalog with it. A key written twice
   in one mapping was ignored before and is refused now, for the whole catalog:

   ```bash
   docker compose run --rm -T vm-automation python -c \
     'from app.template_manager import load_template_config; load_template_config(); print("catalog: ok")'
   ```

   If you maintain your own Compose file, pass `ACCESS_NOTE_PROXMOX`,
   `ACCESS_NOTE_AWS` and `ACCESS_NOTE_GCP` to `vm-automation` to use them. If an
   AWS image reads the instance metadata without a session token (IMDSv1),
   update it. Then `docker compose up -d`, which starts the proxy again, and
   tell signed-in people to reload.
5. **Check.** `/auth/health` answers, `/list` is 404 and `/api/labs` is 401
   without a session. Sign in as a student, launch a lab, watch it reach My labs
   and destroy it. On the Settings page the lab catalog has no errors. Look for
   Proxmox machines that an earlier version left behind without a record: the
   portal sends the alert "Nobody knows the Proxmox machine ..." with the VMID
   and the node when a launch needs its name. Check that nobody uses the machine,
   also no other portal on the same cluster, and remove or rename it by hand.
6. To use `deploy_order`, follow "Turn it on" in `docs/CLOUD_BACKENDS.md`. With
   the default `on_unavailable: next`, an outage of the first backend sends new
   labs to the next one, which may cost money. `AWS_MAX_VMS` and `GCP_MAX_VMS`
   remain the upper limit.

For every later change of the image, `scripts/list_unsettled.py` must print
nothing while the portal serves, and again after you stop it, in a one-off
container of the same image (`docs/PRODUCTION_DEPLOYMENT.md`).

#### Rollback

**Drain on the new release first.** The previous release has no jobs: it does not
continue a destroy that was cut short, and its lab stays listed. It cannot keep a
replaced lab apart from its replacement, and it cannot settle a launch whose
outcome is unknown. Follow "Turn it off or roll back" in
`docs/CLOUD_BACKENDS.md`, run `scripts/list_unsettled.py` until it prints
nothing (exit status 0), stop the portal and run it once more, on the same image.
Then run the previous image, with the same `COMPOSE_FILE`. Keep
the database: the previous release ignores the added tables and columns, and its
own inserts leave them empty. It ignores `deploy_order` too and runs those groups
on Proxmox, so give a group that should stay on a cloud its `backend:`, and keep
each cloud in `ENABLED_BACKENDS` while it has machines. An emergency rollback
without the drain leaves a begun destroy half done: the rest of the lab runs on
and stays listed, and the new release **goes on with that destroy when it
returns**, even if people have used the machines meanwhile. A launch that was
running may leave machines without a record, which the previous release neither
shows nor removes before their end time; the new release finds them when it
returns.

## [2.3.1] - 2027-01-02

Fixes for lab networks after a term changeover, for Extend and Destroy in My
Labs, and for multi-machine labs. There is no migration.

### Fixed

- A new roster no longer gives a student the lab networks of an administrator
  whose account stays from an earlier term. That student could not register,
  and the Headscale policy let them into the administrator's labs. The roster
  seed and `import_students.py` now give each student the first pair that no
  account, roster row, group or KOTH game holds.
- `term_changeover.sh` refuses, before it changes anything, a roster that does
  not fit beside the administrators' networks, and an account that stays on the
  roster without a complete pair of networks. `import_students.py` refuses such
  an account too, and `migrate_add_vlan.py` also repairs one that lacks only the
  internal network.
- An administrator on the new roster gets the new VPN key before the old one
  expires. Before, the dashboard went on showing the expired key.
- `/create` refuses an individual lab, with status 409, while the roster gives
  the account's networks to another person too, or when the account's networks
  change while the request waits.
- Extend and Destroy in My Labs work in a browser view inside another app, as on
  some tablets. They did nothing there, without a message, because such a view
  shows no browser dialogs. The question and any error are now part of the page.
- The answer to that question is only for the machines it was asked about. If
  another member of the group destroys and launches the lab meanwhile, `/destroy`
  and `/extend` answer with status 409 and change nothing. A lab that waits for
  an answer keeps its button locked when the list is loaded again. If no answer
  comes within 5 minutes for Destroy or 1 minute for Extend, the page looks at
  the list instead. It never sends the request a second time.
- Launching a lab again no longer deletes the running machines of an
  administrator's own copy when the lab has gained a machine or one is gone.
  `/create` answers with status 409, names the machines that are still there
  and says to destroy the copy first.
- The catalog check refuses `requires_group: true` with a `group_mode` that is
  not literally `true`, such as `"false"` or `1`. A launch is refused when a
  setting that decides who the lab is for changes from `false` to `0` while the
  request waits.
- Multi-machine labs:
  - A failed-deploy survivor line that the portal cannot read keeps its fixed
    address. No lab can use that address until an operator has checked the guest
    and deleted the line. If not even the address can be read, every lab with
    fixed addresses waits for that, and only those.
  - `address`, `start_after` and `ready` inside an `aws:` or `gcp:` block are
    refused. Before, they were ignored.
  - A lab with `start_after` and a machine without a name can be launched.
  - A machine whose start task takes longer than 120 seconds fails the launch
    also when a slow answer reports success later.
- `accept_lab_network.py` refuses a malformed audit credential by name. Before, a
  line break in the token ended in a traceback that showed the token.
- `jumpbox_configure.sh`:
  - It starts a dnsmasq that has stopped, also when no file changed. Before, it
    reported success while no machine could get an address.
  - It accepts a `DNSMASQ_OPTS` with a single option, such as `--log-dhcp`, and
    tests the files that `-C<file>`, `-7<directory>` and
    `--conf-dir <directory>` name.

### Upgrade notes

There is no migration, no new setting, and no change to the Compose files or the
Caddyfile. Only the portal container is replaced. Signed-in users stay signed in
and should reload open pages. Most sites only change the version; each step
below says whom it is for.

1. If you ran a term changeover or imported a roster with an earlier release,
   check that no account shares a network with another person on the roster. This
   query must return no row:

   ```sql
   SELECT u.login_id AS account, w.login_id AS roster_login
   FROM users u JOIN student_whitelist w ON w.login_id <> u.login_id
   WHERE (w.entry_vlan_tag IN (u.entry_vlan_tag, u.internal_vlan_tag)
          OR w.internal_vlan_tag IN (u.entry_vlan_tag, u.internal_vlan_tag))
     AND NOT EXISTS (SELECT 1 FROM users r WHERE r.login_id = w.login_id);
   ```

   If it returns one, follow the steps in `docs/AUTHENTICATION.md`, "Lab
   networks", in their order: pause launches, destroy the labs of the account,
   take its networks away, give it new ones, and only then apply the network
   policy. Machines keep their networks when the account loses them.

2. Only with fixed lab addresses on Proxmox: if
   `data/untracked-survivors.jsonl.corrupt` exists, check each guest it names
   and delete the lines of those that are gone. A fixed address in that file is
   no longer given to a lab, and a cut-off line stops every lab with fixed
   addresses ("Failed-deploy survivors" in `docs/PRODUCTION_DEPLOYMENT.md`).
3. If you use a jumpbox, run the new `jumpbox_configure.sh` without `--apply`. It
   says "dnsmasq is not running" if the service has stopped.
4. Look through `templates.yaml`. A lab cannot be launched any more with
   `address`, `start_after` or `ready` inside an `aws:` or `gcp:` block, or with
   `requires_group: true` and a `group_mode` that is not literally `true`. Remove
   or correct the key. After the upgrade, `/templates`, opened as an
   administrator, lists every such lab under `config_errors`.

#### Rollback

Run the previous version again. No database restore is needed.

## [2.3.0] - 2027-01-02

Administrators can try a group lab on their own, staff-only labs included. The
portal stays usable while Proxmox is unreachable, and a lost connection no
longer looks like a failure. There is no migration.

### Added

- An administrator can launch a group lab, staff-only labs included, just for
  themselves. The launch page asks who the lab is for: a student group or "Just
  me", which runs it on the administrator's own networks. Students do not see
  that copy. A copy for a group is for its members, as before. See "Trying a
  group lab as staff" in `README.md`.
- `requires_group: true` in the lab catalog, for a group lab that needs several
  people. It removes "Just me" for that lab. `/create` refuses the lab if the
  value is not `true` or `false`, or if `group_mode: true` is missing.

### Changed

- `/create` refuses a group lab from an administrator who names neither a group
  (`group_slug`) nor themselves (`deploy_for=me`) with status 400. Before, the
  status was 200 with an error.
- `/create` refuses `group_slug` and `deploy_for` from an account that is not an
  administrator's, with status 403. Before, it ignored `group_slug` and launched
  the lab for the account's own group.
- `/create` refuses a launch when the lab's `group_mode`, `admin_only`,
  `requires_group` or `koth_mode` changes in the catalog while the request waits.

### Fixed

- While Proxmox is unreachable, My Labs answers within about 10 seconds, still
  lists every lab and says that the lab server cannot be reached. Before, it
  could take several minutes. Machine details, Destroy, Extend, bulk destroy
  and the node page no longer wait several minutes either. This also covers a
  Proxmox that accepts connections and never answers.
- A dropped connection during Destroy, Extend or a lab deployment is no longer
  shown as a failure. The page says that the connection was lost, and after
  Destroy or Extend it reads the lab list again. No request is sent twice.
- Launching a lab that already runs says so. Before, the page said that machines
  were created and listed them without a name.
- With a Proxmox API token, an outage no longer counts as failed deletes or
  raises "failed to delete" alerts. With a token or a password, the same holds
  for an outage that begins while expired machines are being deleted.
- Error messages about a failed Proxmox connection no longer show the server's
  address to students. The portal log has the detail.
- After an outage, forgotten machines are cleaned up as soon as Proxmox is
  back, not up to ten minutes later.
- Comments in `.env.example` no longer become values. `SMTP_SERVER`,
  `FIXED_NODE` and other empty settings had their comment on the same line, and
  Compose used it as the value.
- A new site whose roster file is present at the first start can start.
- Google Cloud: when Google refuses a request, for example because a lab's image
  was deleted, the portal log now names Google's reason code and the setting
  it is about. Before, it only showed the HTTP status.
- The launch page shows what a cloud machine really is, for example "Google
  Cloud, e2-medium". Before, it said "LXC, MB RAM, core". A machine that
  `proxmox.name` renames has that name there too. My Labs no longer shows a
  memory size and core count for a cloud machine, because the portal does not
  record its size.
- The Connect column of My Labs says "SSH" instead of "SSH via jumpbox". Cloud
  machines and some sites have no jumpbox.
- `jumpbox_configure.sh` can join a jumpbox to Headscale 0.29 again. Headscale
  refused the tag request that the script sent together with a tagged key. A
  jumpbox that is already connected was not affected.
- `docs/CLOUD_BACKENDS.md`: the command that joins a cloud router to Headscale
  0.29 works again and keeps the key off the command line. Google Cloud has
  steps to block lab DNS and to give the portal's service account only the
  permissions it uses.

### Security

- Google Cloud: the runbook's firewall rule let lab machines reach every port
  of the router's own address, with only the router's own filter in the way.
  It now admits only traffic for the tailnet.

### Upgrade notes

1. There is no migration, no new environment variable, and no change to the
   Compose files or the Caddyfile. The catalog has one new optional key,
   `requires_group`. Only the portal container is replaced. Signed-in users stay
   signed in and should reload open pages.
2. Run `python3 scripts/preflight_env.py .env`. It now warns about each value
   that starts with `#`. A `.env` copied from an earlier `.env.example` has
   comments there: empty the value, or move the comment to its own line.
3. If you use Google Cloud, narrow the `<site-id>-router-from-labs` firewall
   rule and check that the router has no service account
   (`docs/CLOUD_BACKENDS.md`, "Google Cloud one-time setup", steps 2 and 3).
4. Copy the new `jumpbox_configure.sh` to each jumpbox before you next join
   one. A connected jumpbox needs no run.
5. Before you add `admin_only: true` to a lab that students could launch, destroy
   its running copies under All VMs. A copy that already runs is not marked as a
   staff lab: its owner still sees, extends and destroys it.
6. Before you remove a person's administrator role, destroy the staff-only labs
   that they launched with "Just me". The labs are hidden from the account, but
   the person can reach the machines until they expire.
7. If you have your own client for `/create`: an administrator's request for a
   group lab needs `group_slug` or `deploy_for=me`, and is refused with status
   400 without one, no longer 200. Any other account must send neither field;
   the answer is 403.

#### Rollback

No database restore is needed: keep the database and `data/`, and run the
previous version again. **Destroy the staff-only labs that administrators
launched with "Just me" first.** The previous release shows such a lab to its
owner even when the account is no longer an administrator's. Let launches in
progress finish, destroy the machines under All VMs, and continue when this
query returns no row:

```sql
SELECT vmid, vm_name, student_name, template_name, expires_at FROM vm_records
WHERE staff_managed = 1 AND owner_group_id IS NULL AND koth_game_id IS NULL AND destroyed = 0;
```

## [2.2.1] - 2026-12-29

Fixes for machine ownership, King of the Hill games, sign-in security and the
term changeover. It has no migration and no new setting. Read the upgrade
notes for the scripts to update on the operator host.

### Changed

- "Test Alerts" shows whether each channel was sent, partly sent, skipped or
  failed. In the API response, `success` is now `false` when any channel
  failed.
- Hiding the KoTH map or scoreboard no longer hides a team's own boxes and
  score from that team.
- `submission_count_limit` on a KoTH flag must be 1, because each team can
  score a flag once. Flags saved with another value can still be edited.
- Every machine of a lab needs its own name. A lab where two machines get the
  same name, also through `proxmox.name`, is not deployed, and staff see it
  among the catalog problems.

### Fixed

- Deploying a lab no longer destroys another owner's machine that is still
  being created under the same name.
- Deleting a group no longer destroys another group's machine. The delete is
  refused, before anything is destroyed, when a machine's owner is unclear
  or a KoTH game uses the group. The message names the machine and what to do.
- A group cannot be deleted, and its VLANs cannot be changed, while one of its
  failed deploys is still being cleaned up. The leftover machine may still use
  those VLANs.
- A group's VLANs cannot be changed, and the group cannot be deleted, while
  one of its labs is deploying.
- Destroy and Extend no longer act on a different Proxmox guest that reused
  a machine's VMID.
- Two simultaneous Extend requests extend a lab once. The refusal message now
  states the actual rule: one machine must have under 60 minutes left.
- KoTH machines stay up until the game ends, not until the lab's
  `uptime_minutes` run out. If a game's scorer stops, it is restarted. If a
  timed game still does not end by itself, its machines are removed 15 minutes
  after its end time, or when `uptime_minutes` run out if that is later.
- KoTH redeploy waits until every old machine is confirmed gone. If one is
  not, it creates nothing, names the machine and can be retried.
- KoTH redeploy also waits, and destroys nothing, while an earlier failed
  deploy of the game is still being cleaned up.
- A KoTH game whose time ran out about 15 minutes ago or more cannot be
  extended, because its machines may already be gone. Before, the extension
  was accepted and the game could lose machines.
- Ending or editing an old KoTH game no longer affects the running game's
  scoring.
- KoTH flags with non-ASCII characters can be submitted, and a malformed
  submission gets a 400.
- Containers are started only after Proxmox has finished creating them.
- A lab machine renamed with a nested `proxmox.name` is checked, cleaned up
  and linked to its KoTH box under that name.
- A group with running machines can be renamed.
- The term changeover refuses to purge the database while student machines
  exist or deployments are running. Before, it deleted the records and left
  the machines on networks that new students were then given.
- `jumpbox_configure.sh` turns the SSH filter and the other protections back
  on if they were stopped, and retries a step that failed in an earlier run.
  Before, it could print "Done" with the filter off.
- The Headscale peer watchdog does not restart Headscale during a roster
  change.
- `import_students.py`, `migrate_add_vlan.py` and `init_db.py` no longer
  disturb a running KoTH game, and the import accepts a CSV with a byte
  order mark.
- `setup-production.sh` keeps a copy of `.env` before overwriting it, keeps
  its `SITE_DOMAIN` and shows the HTTPS address.
- `sync_template.sh` uses its own directory for each run. A leftover backup
  no longer blocks an automated copy, reusing a backup on the target node
  completes, and backups it did not create are kept.

### Security

- Failed sign-ins and registrations are limited per login and address, per
  address and per login. See "Attempt limits" in `docs/AUTHENTICATION.md`.
- Registration gives the same message for an unknown login, a wrong SIS User
  ID and an existing account.
- The portal refuses state-changing requests that another website makes a
  browser send.
- A failed webhook alert no longer writes the webhook URL to the log.
- Hidden KoTH maps and scores no longer show through live events or the
  machine pages.
- A broken lab catalog no longer shows its path or parser error to students.
  The portal log has the detail.
- A password reset also ends a session that was being opened with the old
  password at that moment.

### Removed

- Unused operator scripts. Use these instead:
  - `add_missing_columns.py`: run `scripts/migrate_db.py`, which adds the same
    column and table.
  - `fix_database.sh`, which deleted the database volume: run the
    migrations (see `docs/PRODUCTION_DEPLOYMENT.md`, "Redeploy an Existing
    Production Host").
  - `deploy_auth.sh`: set the values in `.env`, start the stack as
    `docs/DEVELOPMENT.md` or `docs/PRODUCTION_DEPLOYMENT.md` describes, and
    import the roster with `scripts/import_students.py`.
  - `cleanup_db.py`, which deleted every VM record without destroying
    the machines: destroy VMs from the portal.
  - `app.py`: start the portal with `run.py` or `run_prod.py`.

### Upgrade notes

1. There is no migration, no new setting, and no change to the Compose files
   or the Caddyfile. End any King of the Hill game first, because the restart
   interrupts scoring. Only the portal container is replaced; signed-in users
   stay signed in and should reload open pages.
2. You can upgrade the portal first and the scripts later. Portal 2.2.1 works
   with the operator and jumpbox scripts of 2.2.0. Then update:
   - **The checkout on the operator host**, to this release's tag. It has the
     new `term_changeover.sh`, `headscale_peer_watchdog.sh` and
     `sync_template.sh`. If the watchdog runs from another copy, update that
     copy too. **Do this before the next term changeover:** the 2.2.0 script
     still purges the database while student machines exist.
   - **The copy of `jumpbox_configure.sh` on each jumpbox**
     (`docs/JUMPBOX.md` has the copy command). The configuration it writes is
     the same as in 2.2.0, so this release does not need an `--apply`. Do a
     dry run with the options you normally use. If it lists a
     `systemctl enable` or `systemctl start`, that protection is off: run it
     with `--apply`.
3. If you use a webhook for alerts and a send has ever failed, the old portal
   log may contain its URL. Replace the webhook.
4. If you run your own proxy instead of the bundled Caddy, set
   `TRUSTED_PROXY_HOPS` to the number of proxies and pass the original `Host`
   header on. Without the first, all users share one address, and 100 failed
   sign-ins block everyone for up to 15 minutes. Without the second, the
   portal can refuse its own forms.
5. The corrected machine name check can refuse a staff lab whose
   `proxmox.name` overlaps another lab's. Rename one of the machines. A lab
   with two machines of the same name is refused as well.
6. A King of the Hill game without a duration now keeps its machines until
   you end it. Before, they were removed when the lab's `uptime_minutes` ran
   out.
7. If a cron job or a runbook uses one of the scripts under "Removed", switch
   it to the replacement named there.

#### Rollback

Set the previous image version and run `docker compose up -d`. No database
restore is needed. End any King of the Hill game first. Keep the new operator
and jumpbox scripts; they work with portal 2.2.0.

## [2.2.0] - 2026-12-21

Multi-machine labs: fixed internal addresses, lab DNS and ordered starts
with readiness checks. It also fixes the term changeover and key rotation
for Headscale 0.29, stops hosts on group and KoTH internal networks from
opening connections to staff and portal addresses, closes a DHCP cross-VLAN
leak on the jumpbox, and makes the jumpbox scripts fail safely when a network
change does not take effect. It adds one migration, so read the upgrade notes
before you upgrade from 2.1.0.

### Added

- Proxmox QEMU labs can reserve internal addresses (`address`), use a named
  machine for DNS (`dns`), and start in dependency order (`start_after` and
  `ready`). The portal waits for confirmed starts and checks readiness with
  the guest agent or TCP. If a start or check fails or times out, it cleans up
  the deployment. See [Multi-machine labs](docs/MULTI_MACHINE_LABS.md).

### Fixed

- Term changeover and key rotation identify Headscale keys by owner and
  key ID. Term changeover preserves tagged infrastructure nodes.
- The jumpbox protection check accepts the host's NTP client
  (systemd-timesyncd) on its UDP socket. Before, the client's socket made
  the check fail, and group and KoTH deploys stayed refused until the next
  `apply_headscale_policy.sh --apply`.
- Jumpbox configuration now checks that every lab VLAN has its IPv4 gateway
  after Netplan runs. If a gateway is missing, it restores and reapplies the
  previous configuration instead of reporting success.
- Lab network activation accepts a Proxmox audit token with `Sys.Audit`
  granted on `/` without propagation. `VM.Audit` must still cover all guests.
- Redeploying a lab while a machine from an earlier failed deploy is still
  being cleaned up now returns HTTP 409 with "try again in a few minutes".
  Before, it told the student to destroy an active deployment they could not
  see.

### Security

- A host on a group or KoTH internal network can no longer open connections
  to the staff and portal addresses in `JUMPBOX_TAILNET_STAFF_IPS`. The
  jumpbox now lets traffic from those networks to a staff address through
  only as replies to connections the staff address started. Before, a player
  on an internal network could connect to any service on a staff device or
  the portal host's Tailscale address. Re-run `jumpbox_configure.sh --apply`
  (upgrade note 3) to install the new rule; it also cuts off any connection
  such a host had already opened.
- The jumpbox ties each DHCP range to its own VLAN interface with
  `dhcp-range=tag:vlan<N>,...`. A guest can no longer request an address
  from another VLAN's pool using DHCP option 118. Fixed reservations did
  not have this problem.

### Upgrade notes

1. Stop the old portal. Before starting the new one, run the migration from
   the new image:
   ```bash
   (
     set -e
     for migration in migrate_add_vm_lab_network.py; do
       docker compose run --rm -T vm-automation python scripts/$migration
     done
     echo "migrations: ok"
   )
   ```
   It adds `vm_records.lab_address`, `start_wave` and `ready_check`, and the
   `lab_network_activation` table. The previous release ignores them.
2. To use fixed addresses and lab DNS, set the same `LAB_FIXED_HOSTS` in
   the jumpbox's `scripts/site.env` and the portal's `.env`. Check the dry
   run for leases the new range would retire and check
   `JUMPBOX_DHCP_RESERVATIONS` for reservations in that range. Follow the
   [`static_mac` migration](docs/MULTI_MACHINE_LABS.md#moving-from-a-static_mac-reservation)
   and destroy the affected labs before applying.
3. Re-run `scripts/jumpbox_configure.sh --apply` on each jumpbox, even if
   you do not use fixed addresses. Its dry run shows each `dhcp-range` line
   gaining its `tag:vlan<N>`. It checks the complete dnsmasq
   configuration with the service's options before installing it. It then
   stops and starts dnsmasq. If no new process starts within ten seconds,
   it restores the previous dnsmasq files, service drop-in, network
   configuration and any changed leases. On a new jumpbox, it installs
   `dnsmasq-base` first and holds the service start until the new
   configuration passes its checks.
4. If you set `LAB_FIXED_HOSTS`, record the jumpbox fingerprint from the
   new image with `scripts/accept_lab_network.py <sha256> --apply`. Use a
   separate read-only Proxmox audit token.
5. For guest-agent readiness on Proxmox VE 9, use `VM.GuestAgent.Audit`.
   For TCP readiness, install the staff IP with
   `scripts/apply_headscale_policy.sh --apply`. Verify reachability without
   opening portal ports to guests.
6. Upgrade Headscale to 0.29.8 or a later 0.29.x before running the term
   changeover or key rotation. The first changeover reissues legacy keys
   for carried-over users. Already-enrolled devices stay connected; only
   new enrollments need the new key.

#### Rollback

Remove groups using the new keys from the catalog, let in-progress deploys
finish, and stop the portal before switching images. Keep the new schema,
activation row and jumpbox lab-hosts file for existing labs. Keep the new
jumpbox scripts: an older `jumpbox_configure.sh --apply` restores untagged
DHCP ranges.

## [2.1.0] - 2026-12-15

Security fixes for lab access, the term changeover, deployment settings and
the jumpbox, plus fixes to group imports. It adds one migration and new
settings, so read the upgrade notes before you upgrade from 2.0.0.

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
- `deploy_auth.sh` makes `.env` owner-only before it writes a secret
  to it.
- `scripts/preflight_env.py` checks the Proxmox token settings. It warns if
  other users can read or write `.env`.

#### Jumpbox and Headscale policy

- The portal refuses Proxmox group and KoTH deploys when the jumpbox
  protection file or either firewall table no longer matches the last
  apply. It also refuses them if the SSH filter or listening sockets are
  unsafe, or if it has no successful check in the last eleven minutes.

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

### Fixed

- Re-importing unchanged group YAML keeps the VLAN pair and membership
  records. Omitting VLAN tags keeps the group's current pair.
- The group YAML preview lists the members the import will set. It warns
  about roster students who have not registered. Import again after they
  register.
- The roster import and group YAML preview warn about disabled accounts.
- Group YAML no longer assigns VLANs used by a KoTH game or assigns a
  protected VLAN as an entry network. It rejects invalid VLAN pairs.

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
7. Before starting the new portal, run `scripts/migrate_add_protected_vlans.py`
   from the new portal image. It creates the verification table.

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
5. For Proxmox group or KoTH labs, update the operator checkout and run
   `scripts/apply_headscale_policy.sh --apply`. This installs the read-only
   protection reader on the jumpbox. Grant the watchdog account sudo for
   that command only, then enable or update the five-minute timer. See
   `docs/JUMPBOX.md`, "Headscale peer watchdog". New deployments of these
   labs stay closed without current verification.

#### Changed behavior

- Group YAML does not add or move disabled accounts. Neither import enables
  a disabled account. See `docs/AUTHENTICATION.md` for how to remove an old
  account without deleting shared lab or KoTH history.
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

#### Rollback

2.0.0 ignores the new `protected_vlan_verification` table, so no database
restore is needed. The jumpbox protection reader and its sudoers line can
stay. After a rollback, 2.0.0 again trusts its protected VLAN record without
a live jumpbox check, and `/create` again deploys hidden labs. Upgrade again
as soon as you can.

## [2.0.0] - 2026-12-12

This stable release includes the changes from rc.1, rc.2 and rc.3.

### Added

| Area | Change |
| --- | --- |
| VPN | `VPN_MODE` defaults to `headscale`. Use `external` for another VPN, such as AWS Client VPN or a site-to-site link. The dashboard shows `VPN_NAME`, `VPN_INSTRUCTIONS_URL` and/or plain-text `VPN_INSTRUCTIONS`, not a Headscale key. Use `none` on a network already routed to the labs. It shows no VPN instructions. Labs stay private in every mode. See `docs/CLOUD_BACKENDS.md`, "Using another VPN" and "No VPN (internal network)". |
| AWS clients | `AWS_CLIENT_CIDRS` sets the client networks AWS security groups admit. It defaults to `100.64.0.0/10` in Headscale mode and is required in other modes. Startup and preflight refuse `0.0.0.0/0`, prefixes shorter than `/8`, overlaps, more than eight entries, or overlap with `AWS_LAB_CIDR`. Stop and recreate every portal process to change it. |
| Cloud routers | Leave `AWS_ROUTER_INSTANCE_ID` or `GCP_ROUTER_INSTANCE` empty to use no router. Deployments do not start or wait for one. The idle-stop job skips that backend. |
| Configuration check | `scripts/preflight_env.py --summary` shows the VPN mode, routers and client networks. The release bundle includes `app/backends/network_slots.py` for these checks. |
| Staging | `LAB_BRIDGE` (default `vmbr0`) and `VMID_RANGE` (unset keeps existing allocation) isolate staging. See `docs/STAGING.md` for the two-client check. |
| Templates | `scripts/sync_template.sh` accepts an optional fifth argument: a replica VMID from 8500 to 8999. |
| Jumpbox | `jumpbox_configure.sh` sets `LimitNOFILE=65536` in `/etc/systemd/system/dnsmasq.service.d/60-jumpbox-limits.conf` so dnsmasq can serve all 401 VLANs. |
| Peer watchdog | `scripts/headscale_peer_watchdog.sh` checks roster and `JUMPBOX_TAILNET_STAFF_IPS` peers every five minutes without writing policy. If Tailscale is Running but peers are missing, it restarts Headscale once. It waits `HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL` seconds (default 1800) between restarts unless a healthy run intervenes. It fails if Tailscale is down or peers do not return. |

### Security

#### Lab access and isolation

| Area | Change |
| --- | --- |
| Staff-only labs | Set `admin_only: true` and `group_mode: true`. Only admins can deploy, Extend or Destroy these labs. Students get 403. Group members see the lab read-only on the dashboard, not on the launch page. It does not take their own lab slot. The portal refuses a second live copy on that group. `vm_records.staff_managed` keeps protection when you rename or remove the catalog group or clear `admin_only`. |
| Catalog | The portal refuses non-boolean `admin_only`, use without `group_mode` or with `koth_mode`, `/` in the staff-only display name, and machine names shared with another group-mode lab. A KOTH game never uses a staff-only group. |
| Group membership | `/list` and `/api/vms` show group labs only to current members, as `/api/vms/<id>` already did. Extend and Destroy recheck rights after locking. |
| Deployment | `/create` checks slots and duplicates after locking. A group change returns 409 (`Your group changed; reload and try again`). A machine name claimed by another lab, including in a failed-deploy survivor file, returns 409 with no changes (`Another lab already uses the machine name ...; nothing was changed`). Unreadable inventory or survivor files return 503 with no changes. Cleanup rechecks ownership before deleting guests and leaves other deployments' guests and records alone. |
| Lab egress | Every `jumpbox_configure.sh --apply` needs `nft` and `/etc/jumpbox/tailnet-protection.json`. `jumpbox-lab-egress.service` loads `inet jumpbox_lab_egress` before enabling IP forwarding. The sysctl file no longer enables it. The table counts and drops lab traffic to the management NIC or other interfaces except `tailscale0` and VLANs. |
| Protected networks | Lab egress drops traffic both ways between `tailscale0` and internal VLANs of groups and non-ended KOTH games. Only single addresses of live non-roster nodes in `JUMPBOX_TAILNET_STAFF_IPS` are exempt. Protection needs a loaded staff-only SSH filter that denies roster devices and a jumpbox without proxy-capable listeners. |
| Admission | Proxmox group and KOTH deployments need their internal VLAN in `protected_vlans` (`scripts/record_protected_vlans.py`). The portal does not reuse recorded tags for entry or student internal VLANs. Policy refuses base rules that expose protected networks to roster devices. |

#### Term changeover

- Before stage 1, `scripts/term_changeover.sh --apply` prepares local `data/` (`0755`), local backups even
  in worktrees, and portal backups. Preflight tests staging and backup directories and group `1000`
  on the portal. It refuses unwritable portal `data/`, symlinked `data/` and linked or unreadable live files.
- Stage 1 sends the checkout's `headscale_term_changeover.sh` and roster over one SSH connection. The
  Headscale host checks the helper's SHA-256 before any change and reports the hash. It runs the helper
  from a sealed memory file. Neither incoming file goes to disk.
- The changeover, `scripts/build_students_merged.py` and `scripts/convert_canvas_roster.py` write rosters,
  keys and backups as `0600`. The portal roster stays `0640`, group `1000`. The tools replace a roster
  with wider permissions even if content matches. The helper stages `students_with_keys.csv` as `0600` before removing users.
  It replaces the live file only after all keys are ready.
- Backups, staging and rollback use fresh owner-only files from `mktemp`. Failed delivery removes the
  staging copy. Git ignores `data/.changeover/` and old and new temporary names (`.tmp`, `.restoring`).
- Whitelist seed failures log only the error class. Database engines hide bound values such as pre-auth keys.
  Never commit, push or force-add `data/students_merged.csv`. Students get keys on the dashboard.

### Fixed

| Area | Change |
| --- | --- |
| Changeover dry run | Refuses a directory, symlink or unreadable `students_with_keys.csv`. If stage 1 needs changes, even departures only, stages 2–4 show what they will do with new keys. The dry run exits 0 with `Changes pending; run --apply.` It reports `Changeover complete. Every stage has nothing to do.` only if the jumpbox and portal record also need no changes. |
| Jumpbox SSH | On Ubuntu 24.04, policy accepts systemd (PID 1) only on a TCP listening socket shared with `sshd` and no other process. |
| Group deploys | An admin's Proxmox group deploy requires the group's VLAN pair but not a personal pair. Students still need their own pair. |
| KOTH | MySQL uses the generated `accepted_singleton` column for uniqueness in `koth_flag_submissions`. Wrong guesses no longer block a flag or return 500. `KOTH_STREAM_REVALIDATE_SEC` (60 seconds by default) bounds stream access after logout, password change, account disablement or deletion, or a game change. The timer and end button send `game_ended` before VM teardown. The stream closes and the browser reconnects. Only the end button response includes `destroyed_vms`. |
| Display and Compose | Dark-mode VPN instructions are readable. All shipped Compose files pass `KOTH_*` including `KOTH_DEFAULT_SCAN_INTERVAL_SEC`. Unset values keep their defaults. |
| Operator tools | `scripts/term_changeover.sh`, `scripts/headscale_term_changeover.sh`, `scripts/sync_template.sh` and `setup-production.sh` are executable. `scripts/README.md` gives the VLAN audit command from the repository root. |
| Release publishing | One approval suffices. The GitHub Release job waits for the approved image and attestations. It needs only `contents: write`, not a separate `release` approval. |

### Upgrade notes

From 1.1.0, upgrade only at term changeover. Follow `docs/INTERNAL_VLAN_ROLLOUT.md` in order.
See `docs/JUMPBOX.md` and `docs/TERM_CHANGEOVER.md`. Stop at the first failure.
From any 2.0.0 rc, pull the image and restart. No migration or new setting is required.
From rc.1 or rc.2, follow step 1's changeover requirements. From rc.1 only, reinstall the watchdog
and run the policy dry run with the new scripts. Expect no changes; apply if it reports differences.

#### Preconditions and portal upgrade

1. **Preconditions.** Announce a maintenance window. Pause access, end KOTH games and destroy group
   deployments. Move student-facing Proxmox group and KOTH hosts from internal to entry networks.
   Run the staging and access checks in the runbook. Record the old `JUMPBOX_VLAN_BANDS` from `.env`:
   the old default is `entry:100-200:0:0 group-entry:300-399:200:2 group-internal:400-500:300:4`.
   - Set `NEW_VLAN_BANDS=` to your new layout. Add a non-overlapping `internal` band the same size
     as `entry`. Put custom group pools in `group-entry` and `group-internal`. The new default is
     `entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4`.
   - From the new checkout, run `docker exec <PORTAL_APP_CONTAINER> python scripts/export_network_slots.py | python3 scripts/audit_vlan_pairs.py --bands "$NEW_VLAN_BANDS" -`.
     `--bands` must match the export's layout if present. The old portal has none. Continue only if it prints
     `ok`. On Proxmox, set `JUMPBOX_SSH` in `scripts/site.env`. Check that `tailscale status --json` over SSH reports Running.
   - In `.env` and `scripts/site.env`, remove `JUMPBOX_VLAN_BANDS`, `GROUP_ENTRY_VLAN_*` and
     `GROUP_INTERNAL_VLAN_*`. Set the same `VLAN_BANDS` or leave both unset for the new default.
     Leave `LAB_BRIDGE` and `VMID_RANGE` unset in production. Pass `VLAN_BANDS` in custom Compose
     files as in `docker-compose.yml` and `docker-compose.prod.yml`. For new VPN modes also pass
     `VPN_MODE`, `VPN_NAME`, `VPN_INSTRUCTIONS_URL`, `VPN_INSTRUCTIONS` and `AWS_CLIENT_CIDRS`.
     Default AWS security groups, existing Headscale settings and configured routers need no change.
   - For changeover, use a git checkout of `v2.0.0`, the tag for the release the portal will run, not the
     bundle. Use Linux storage (the WSL Linux home works). The script refuses Git Bash, MSYS, Cygwin
     and Windows-backed data, backup or temporary directories. The Headscale host needs Linux and Python 3.8+ with `os.memfd_create`.
     Use `chmod 600` on existing local `data/students_merged.csv` and Headscale `students_with_keys.csv`.
     Keep failed-deploy survivor files in `data/` through upgrades and restores. Include them in backups.
2. **Deploy the portal** with your site's Compose stack. For a checkout build with no `COMPOSE_FILE`
   in `.env`, run `export COMPOSE_FILE=docker-compose.prod.yml`. Run `docker compose build vm-automation`
   or `docker compose pull vm-automation`, then `docker compose stop vm-automation`.
   - Run migrations from the new image with the old portal stopped. First run
     `scripts/migrate_koth_flag_submission_index.py --check` in that image. Do the migration between
     games: it exits 2 on an active game unless you pass `--during-game`. Reads continue but flag
     submissions wait (`ALGORITHM=COPY, LOCK=SHARED`). MySQL 8.0 took 0.3 s for 2,000 rows, 0.6 s
     for 20,000, 2.3 s for 200,000 and 17 s for 1,000,000. The migration repairs tables made by
     `db.create_all()` and skips tables made by `migrate_add_koth.py`.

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

   - Continue only after `migrations: ok`. Check that `SHOW CREATE TABLE koth_flag_submissions`
     lists `accepted_singleton` in the unique key. `vm_records.staff_managed` is `BOOLEAN NOT NULL DEFAULT FALSE`.
   - Migrate before the layout steps: `scripts/accept_vlan_layout.py` reads `vm_records.staff_managed`.
     Then seed the layout record (skip only if no student pairs are stored):
     `docker compose run --rm -T vm-automation python scripts/migrate_add_vlan_layout_record.py --bands '<pre-upgrade layout>'`.
     Or use `--site-env <path>` with the old file. It reads `VLAN_BANDS`, then `JUMPBOX_VLAN_BANDS`,
     then the old default. The seed validates all stored pairs.
   - Dry-run `docker compose run --rm -T vm-automation python scripts/accept_vlan_layout.py`. Stop if
     it fails or lists a changed entry network. Otherwise add `--apply`. Tags stay unchanged. Run
     `docker compose up -d`. See `docs/PRODUCTION_DEPLOYMENT.md`, step 3, for schema commands.
   - Run `scripts/apply_headscale_policy.sh --preflight` from the operator checkout. It changes nothing
     and does not contact Headscale. It needs the upgraded portal's `config.vlan_bands`.
     Continue only after the command prints `preflight passed`.

#### After you upgrade

Apply the jumpbox and route steps on Proxmox. Run the changeover and policy steps where you use Headscale.

3. **Adopt the jumpbox.** Follow `docs/JUMPBOX.md` for hand-built setups. Remove `JUMPBOX_TS_ROUTES`
   from the shell, `scripts/site.env` and `jumpbox/site.env` (or `SITE_ENV_FILE`). The script refuses
   `JUMPBOX_TS_ROUTES` or `JUMPBOX_VLAN_BANDS`. At first adoption, set `/etc/jumpbox/tailnet-protection.json`
   to `{"vlans": [], "staff_ips": []}`. Run `jumpbox_configure.sh --apply`, then
   `jumpbox_configure.sh --apply --ssh-staff-only`. Exclude student devices from `JUMPBOX_SSH_STAFF_IPS`.
   Remove student logins and proxies. Check the two base VLAN rules and test staff SSH.
   Install packages in images, not live labs.
4. Set `internal_nic: false` on single-machine individual entry points. Run `scripts/term_changeover.sh --apply <canvas-export>.csv`.
   It checks preflight before stage 1. Keep every `backup:` and `absent-before:` line for rollback.
   On Proxmox, stage 4 must report `verified: the jumpbox lists every roster device as a peer.`
   Install the watchdog (`systemctl enable --now headscale-peer-watchdog.timer`). After a jumpbox
   reboot or Tailscale restart, run `scripts/apply_headscale_policy.sh --apply`. Headscale 0.27.1 can
   lose peers on reconnect. Apply checks `tailscale status --json` over `JUMPBOX_SSH` after reload
   (`JUMPBOX_PEER_WAIT`, default 60 seconds), restarts Headscale once for missing peers, then stops and
   names any still missing. Without Proxmox it skips this check and does not need `JUMPBOX_SSH`.
   It refuses empty `enabled_backends`.
5. Run the production smoke test (rollout runbook, section 6). From a lab VM, test that a ping to the
   management gateway increases the drop counter and that SSH to the jumpbox is refused.
6. Enable J2 only after accepting log-only J1 results: at least seven days with all cross-VLAN flows
   accounted for. Use `jumpbox_configure.sh --apply --no-try --isolate-vlans [--allow-vlans <list>]`
   with the agreed KOTH list. This step can wait for the evidence. Enable two-machine AD labs only
   after J2 and the student isolation check pass.
7. For group and KOTH protection after changeover, give `JUMPBOX_SSH` passwordless `sudo`. Tag an untagged
   jumpbox in place with `headscale nodes tag` and its verified node ID. Drain individual labs too if you
   must re-enroll; their routes go down until restored. In `scripts/site.env`, set `JUMPBOX_TAILNET_STAFF_IPS`
   to staff addresses needing internal access. For KOTH, include the portal host's tailnet address.
   Put these nodes' tailnet users in the base policy's `group:staff`. Verify the grant before service probes.
8. Changeover purges outgoing groups and KOTH games. After new groups and games exist, run
   `scripts/apply_headscale_policy.sh` (dry run), then `--apply`. Re-run with `--apply` whenever you
   create a group or KOTH game, before you deploy it, and after a game ends.
   Dry run compares jumpbox files, the egress unit and loaded table, and the portal record via
   `scripts/record_protected_vlans.py --show`. Upgrade first if it says
   `not checked: the protected VLANs the portal records`. Apply installs and verifies the protection file,
   egress unit and table before installing and verifying policy and peers. It records protected VLANs last.
   Check `tailnet_internal` drops and `tailnet_staff_v4` after apply, not at adoption.
9. Replace routes on every Proxmox router. On the jumpbox, advertise the `/24` routes beside the
   aggregate: `sudo tailscale set --advertise-routes="10.0.0.0/8,$(python3 jumpbox/jumpbox_netgen.py routes --bands "$VLAN_BANDS")"`.
   Unless covered by `autoApprovers`, run `headscale nodes approve-routes --identifier <id> --routes "10.0.0.0/8,<the same list>"`.
   Verify that `headscale nodes list-routes` serves every `/24` before withdrawing the aggregate:
   `sudo jumpbox/jumpbox_configure.sh --apply --tailscale`, or `tailscale set` with the `/24` list
   alone on an unmanaged jumpbox. Without `autoApprovers`, run `headscale nodes approve-routes --identifier <id> --routes "<the list>"`.
10. Before reopening, check students can reach only their own entry and internal networks. Group and
    KOTH players must reach entry networks directly and internal networks only via an entry host.
    Check staff can reach internal hosts and portal probes see every KOTH box (`docs/STAGING.md`, section 7).

#### Changed behavior

- `VLAN_BANDS` replaces `JUMPBOX_VLAN_BANDS`, `GROUP_ENTRY_VLAN_MIN`, `GROUP_ENTRY_VLAN_MAX`,
  `GROUP_INTERNAL_VLAN_MIN` and `GROUP_INTERNAL_VLAN_MAX`. Startup warns and ignores old settings.
  `scripts/preflight_env.py` reports each removed setting still in `.env`. `app.config.get_group_vlan_ranges()`
  is removed. The layout sets the pools, pair offset, roster cap and routes. By default, entry ends at 199
  (was 200), so the roster cap is 100 (was 101). Group entry ends at 399 (was 400). Student internal tags are
  200–299 (`10.<N-100>.1.0/24`). `scripts/migrate_add_vlan.py` refuses all assignments if the pool is too small.
  `scripts/build_students_merged.py` needs `--site-env <path>` or `--bands <VLAN_BANDS>`; changeover
  passes its layout. The export uses `config.vlan_bands`, not
  `jumpbox_vlan_bands`. Policy refuses missing or different layouts on Proxmox.
- Startup and `scripts/preflight_env.py` refuse invalid layouts: missing or repeated bands, overlaps,
  unequal student bands, group-internal smaller than group-entry, invalid addresses, tags outside
  2–4094 or slots above 500 with AWS/GCP enabled. Startup also refuses user or whitelist pairs outside
  the student bands and stored pairs with a missing or different `vlan_layout_record`. If no pairs exist,
  startup records the layout. Explicit group or KOTH tags outside all bands still work with a warning.
- Change layouts between terms with `scripts/accept_vlan_layout.py` (dry run, then `--apply`), or
  return `VLAN_BANDS` to the recorded layout. Acceptance checks live VMs and admission. Processes still
  on the old layout reject deploys with `restart required`. Update portal and operator scripts together.
- Headscale grants each student their own internal VLAN on every enabled backend. Group and KOTH users
  need an entry host to reach internal networks on Proxmox. Cloud and external VPNs do not enforce this
  group and KOTH restriction. J2 and `--allow-vlans` only affect traffic between VLANs. Outside Headscale
  mode, `100.64.0.0/10` is not reserved and `/auth/me` and other user responses omit `headscale_key`.
  A catalog without `admin_only` works as before.
- `/create` returns 409 instead of 200 for a missing VLAN pair. `DELETE /koth/api/games/<id>` removes
  a draft or ended game only if all VMs are marked destroyed, no guests have survivor entries and no
  deploy, end or cleanup is running. Otherwise it returns 409 with the reason (`cleanup-vms`). New
  games cannot replace blocked games or use their VLANs. Other allocations cannot use ended-game
  VLANs until all VM records are marked destroyed. Deleted game history is not kept.
- `HEADSCALE_SCRIPT` in `scripts/site.env` is ignored. Keep the old `headscale_term_changeover.sh` in
  `HEADSCALE_DIR` until you no longer need rollback to 1.1.0 or an rc.
- `.env.example` drops `PROXMOX_PORT`, `APP_PORT`, `MIN_FREE_MEMORY_GB`, `ADMIN_FULL_NAME`, `ADMIN_EMAIL`
  and `ADMIN_STUDENT_NAME`. Unreleased `scripts/image_build/` moved to [lab-image-builder](https://github.com/Ragnar-Security/lab-image-builder).

#### Rollback

See `docs/INTERNAL_VLAN_ROLLOUT.md`, section 8, item 5, for the portal switch. Read "Decide first".
Fix forward if possible after students use the release. Rollback can undo enrollments, labs and access.
Pause access. In the order the runbook gives for the steps you ran:

1. Advertise and approve `10.0.0.0/8` before withdrawing the `/24`s. For isolation-only rollback,
   reapply the old policy with its release's `apply_headscale_policy.sh`. When restoring the outgoing
   roster, restore Headscale's database, keys and policy as one stopped set (Procedure R). Do not restore
   the policy alone. If you must render it again, use the old release's script only after starting
   the restored set and the previous portal.
2. Set `/etc/jumpbox/tailnet-protection.json` to `{"vlans": [], "staff_ips": []}`. Run `jumpbox_configure.sh --apply`
   or reload the table from the file. Keep the lab egress table without the internal tailnet drops.
3. Have an admin destroy staff-managed labs. `SELECT vmid FROM vm_records WHERE staff_managed AND NOT destroyed`
   must return no rows. Drain `"staff_managed": true` from `UNTRACKED_SURVIVORS_FILE` (under `data/` by
   default) and its `.importing` copy. Let 2.0.0 import the guests at startup or expiry, then destroy them;
   or destroy them by hand and remove their entries. Switch to a `templates.yaml` without `admin_only`
   groups. 1.1.0 ignores both fields and could expose those labs and let members destroy them.
4. Stop the portal for the switch. Keep the migrated database and `data/`; 1.1.0 ignores `protected_vlans`.
   Restore a pre-upgrade schema backup only if a migration failed and nothing has been written since.
   Restore the old `JUMPBOX_VLAN_BANDS` in `.env` and `scripts/site.env` in place of `VLAN_BANDS`.
5. If tagged or re-enrolled after backup, match the jumpbox identity and tag to restored Headscale.
   Verify individual access. Keep group and KOTH access closed until policy and firewall enforce isolation.

## [2.0.0-rc.3] - 2026-12-12

Pre-release. Changes from rc.2:

### Fixed
- Protect roster and key files, check changeover prerequisites and require Linux storage.
- Correct the preflight, protection and rollback order in the runbooks.
- Make the operator scripts executable and publish releases with one approval.

### Upgrade notes
For upgrade steps, see [2.0.0](https://github.com/Ragnar-Security/Ragnar-Lab-Playground/blob/main/CHANGELOG.md#200---2026-12-12).

## [2.0.0-rc.2] - 2026-12-12

Pre-release. Changes from rc.1:

### Fixed
- Audit old VLAN exports with `--bands`, check staff peers and report protection drift.
- Accept Ubuntu 24.04 socket-activated SSH and fix admin group deploys.
- Keep ended KOTH games and their VLANs until cleanup allows deletion.

### Upgrade notes
For upgrade steps, see [2.0.0](https://github.com/Ragnar-Security/Ragnar-Lab-Playground/blob/main/CHANGELOG.md#200---2026-12-12).

## [2.0.0-rc.1] - 2026-12-11

Pre-release. Changes from 1.1.0:

### Added
- Add external and no-VPN modes, cloud client networks and optional cloud routers.
- Add per-student internal VLANs, jumpbox egress checks and staff-only labs.
- Check deployment ownership and fix scoreboard streams and MySQL flag submissions.

### Upgrade notes
For upgrade steps, see [2.0.0](https://github.com/Ragnar-Security/Ragnar-Lab-Playground/blob/main/CHANGELOG.md#200---2026-12-12).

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
  one live link. `SEED_ADMIN_ACCOUNT` makes the generic admin account optional.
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

[Unreleased]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.3.1...HEAD
[2.3.1]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.3.0...v2.3.1
[2.3.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.2.1...v2.3.0
[2.2.1]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.2.0...v2.2.1
[2.2.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.1.0...v2.2.0
[2.1.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0...v2.1.0
[2.0.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0-rc.3...v2.0.0
[2.0.0-rc.3]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0-rc.2...v2.0.0-rc.3
[2.0.0-rc.2]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v2.0.0-rc.1...v2.0.0-rc.2
[2.0.0-rc.1]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v1.1.0...v2.0.0-rc.1
[1.1.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/Ragnar-Security/Ragnar-Lab-Playground/releases/tag/v1.0.0
