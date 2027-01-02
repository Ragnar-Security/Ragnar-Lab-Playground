# Production Deployment Guide

This guide covers deploying the Proxmox VM Automation application in a production environment.

## Table of Contents

1. [Prerequisites](#prerequisites)
2. [Pre-Deployment Checklist](#pre-deployment-checklist)
3. [Initial Setup](#initial-setup)
4. [Deployment](#deployment)
5. [Post-Deployment Verification](#post-deployment-verification)
6. [Monitoring and Maintenance](#monitoring-and-maintenance)
7. [Backup and Recovery](#backup-and-recovery)
8. [Security Considerations](#security-considerations)
9. [Troubleshooting](#troubleshooting)

## Prerequisites

- Docker Engine 20.10+ and the Docker Compose v2 plugin (`docker compose`; the
  legacy `docker-compose` v1 binary is not supported)
- Production host: 2 vCPU and approximately 2 GB RAM
- Network access to Proxmox cluster
- Domain name (optional, for HTTPS setup)
- SSL certificate (optional, for HTTPS)

## Pre-Deployment Checklist

Before deploying to production, ensure:

- [ ] Proxmox API credentials are ready and tested
- [ ] Network connectivity to Proxmox hosts is verified
- [ ] Templates are created and available on Proxmox nodes
- [ ] Server has adequate disk space (minimum 20GB free)
- [ ] Ports 80 and 443 are reachable for the Caddy frontend
- [ ] Backup strategy is planned and documented
- [ ] You have reviewed the security considerations
- [ ] For an AWS or Google Cloud backend: the one-time cloud setup, IAM,
      quotas and live contract run in [CLOUD_BACKENDS.md](CLOUD_BACKENDS.md)
      are done

## Initial Setup

### 1. Clone or Copy Application Files

```bash
# If using git
git clone <your-repository-url> /opt/lab-playground
cd /opt/lab-playground

# Or copy files to production server
scp -r /path/to/automation user@production-server:/opt/lab-playground
```

### 2. Configure Environment Variables

```bash
# Copy the example environment file
cp .env.example .env

# Edit with your production values
nano .env
```

Or run `./setup-production.sh`. It writes `.env` (mode 600) from `.env.example`
with a generated `SECRET_KEY` and MySQL passwords, and asks for the Proxmox host
and an API token, falling back to a password with a warning. It collects every
answer before writing and replaces the file in one step, so an interrupted run
changes nothing. On a host that already has `.env`, answering No to "overwrite"
keeps every value in it: only a generated secret that is absent or empty is
filled in, because the database volume and live sessions depend on the others.
If you choose to overwrite it, the wizard reports the path of the mode-0600
backup of the original file and keeps an existing `SITE_DOMAIN` other than the
example. Keep that backup private. Overwriting `.env` does not change the
passwords in an existing database volume.
The connection test reads the values from the written file.

**Critical settings to configure:**

```bash
# Generate a strong secret key
SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))')

# Set Proxmox connection details. An API token is preferred; set
# PROXMOX_PASSWORD only when no token is used.
PROXMOX_HOST=<proxmox-host>
PROXMOX_USER=<token-owner>@pve
PROXMOX_TOKEN_ID=<token-name>
PROXMOX_TOKEN_SECRET=<token-uuid>
PROXMOX_PASSWORD=

# Production refuses a missing or known-default admin password
ADMIN_PASSWORD=<choose-a-password>

# Site identity and public endpoint
SITE_NAME="Lab Playground"
SITE_BRAND_TAG=
SITE_ORG=
SUPPORT_CONTACT=
VPN_LOGIN_SERVER=https://vpn.example.edu
SITE_DOMAIN=lab.example.edu
ACME_EMAIL=admin@example.edu

# Deployment-group configuration path
TEMPLATES_FILE=templates.yaml

# Set strong database passwords
MYSQL_ROOT_PASSWORD=$(openssl rand -base64 32)
MYSQL_PASSWORD=$(openssl rand -base64 24)
```

Further settings (all documented in `.env.example`):

```bash
# Verify the Proxmox TLS certificate (default true). For a self-signed
# cluster set PROXMOX_CA_BUNDLE to a PEM file mounted into the container;
# use PROXMOX_VERIFY_SSL=false only over a private tunnel.
PROXMOX_VERIFY_SSL=true
PROXMOX_CA_BUNDLE=

# Student self-service password reset (default false = ask an admin for a
# reset link). true allows reset with only login + SIS ID: low-entropy, see below
SELF_SERVICE_PASSWORD_RESET=false

# Lifetime of an admin-issued, single-use password reset link (default 60)
PASSWORD_RESET_TOKEN_TTL_MINUTES=60

# 1 behind the bundled Caddy (set by docker-compose.prod.yml); 0 if exposed directly
TRUSTED_PROXY_HOPS=1

# Session cookie: Secure/HttpOnly/SameSite=Lax by default in production
SESSION_COOKIE_SAMESITE=Lax
PERMANENT_SESSION_LIFETIME=7200
```

**Production startup refusals.** Any `FLASK_ENV` other than `development` or
`testing` is production, and the app refuses to start when:

- `SECRET_KEY` is missing, empty, a published example value, or shorter than
  32 characters;
- the database password (`DATABASE_URL` or `MYSQL_PASSWORD`) is empty or a
  published example value;
- `ADMIN_PASSWORD` is missing, a known default, or shorter than 16 characters and the admin account is about to be seeded (`SEED_ADMIN_ACCOUNT` is not `false` and the account does not exist yet);
- `PROXMOX_CA_BUNDLE` is set but the file does not exist;
- `SESSION_COOKIE_SAMESITE` is not a valid value.

`docker-compose.prod.yml` additionally requires `SECRET_KEY`, `MYSQL_USER`,
`MYSQL_PASSWORD`, `MYSQL_DATABASE` and `MYSQL_ROOT_PASSWORD` to be set.

`SITE_BRAND_TAG`, `SITE_ORG`, `SUPPORT_CONTACT` and `VPN_LOGIN_SERVER` may be
empty. Empty branding fields and an empty contact are omitted, and an empty `VPN_LOGIN_SERVER` makes the UI
omit the `--login-server` flag. When set, `VPN_LOGIN_SERVER` must include its
scheme (`https://vpn.example.edu`, not `vpn.example.edu`). `SITE_DOMAIN` and
`ACME_EMAIL` are passed to Caddy by `docker-compose.prod.yml`.

`docker-compose.prod.yml` deliberately does not pass `SESSION_COOKIE_SECURE`
or `SESSION_COOKIE_HTTPONLY` through: the stack is always served over HTTPS
through Caddy, and both flags are forced on in production. Only
`SESSION_COOKIE_SAMESITE` and `PERMANENT_SESSION_LIFETIME` are configurable.

`SELF_SERVICE_PASSWORD_RESET` defaults to `false`. Setting it to `true` lets
anyone who knows a student's login and SIS ID reset that student's password
without an administrator, so leave it off unless that risk is acceptable.

Admin-issued reset links are the recommended recovery path and work whatever
`SELF_SERVICE_PASSWORD_RESET` says. An admin creates one on the people page
("manage", then "Create reset link"), sees it once, and hands it to the student. Each link is
single-use, expires after `PASSWORD_RESET_TOKEN_TTL_MINUTES`, and dies when a
newer one is issued for the same student; the database holds at most one link
per student, so two admins issuing at once leave only the later link working.
The token travels in the URL fragment, so neither Caddy's `access.log` nor
gunicorn's access log records it, and only its SHA-256 is stored. The feature
needs the `password_reset_tokens` table (`migrate_add_password_reset_tokens.py`).
Sites that rely on self-service today can keep `SELF_SERVICE_PASSWORD_RESET=true`
while staff move to links, then turn it off.

Before starting or updating, validate the file:

```bash
python3 scripts/preflight_env.py .env
```

The script is stdlib-only and runs on the host (default file `./.env`). It
prints one `KEY: problem` line per issue, never the values, and exits 1 on
problems or 2 if the file is unreadable. It checks `SECRET_KEY`,
`MYSQL_ROOT_PASSWORD`, `MYSQL_PASSWORD` and `ADMIN_PASSWORD` (present and not
a known default; `ADMIN_PASSWORD` also at least 16 characters),
`SESSION_COOKIE_SAMESITE`, the Proxmox API token settings (below), and that
`PROXMOX_CA_BUNDLE` is readable on the host when verification is on. Mount the
PEM into the container at the same path it has on the host. When users other
than the owner can read or write `.env`, it prints a `WARNING:` line with the
`chmod 600` that fixes it.

Prefer a Proxmox API token to a password: a token can be limited to the
privileges the portal needs and revoked on its own. Set `PROXMOX_USER` to the
user that owns the token (`user@realm`), `PROXMOX_TOKEN_ID` to the token's name
only (the part after the last `!`), and `PROXMOX_TOKEN_SECRET` to the UUID
Proxmox showed when it created the token. Set both token settings or neither.
Every user ID Proxmox accepts is accepted, `!` in the user part included. The
app refuses to start, and the preflight reports a problem, when the user or the
token name is not one Proxmox accepts or has whitespace or control characters,
when the secret has whitespace, control or non-ASCII characters (often a copied
line break) or is not a UUID, or when only one of the two token settings is
set. The messages name the setting, never its value.

The portal's Proxmox user needs `Sys.Audit` on every node that runs labs and
`VM.Audit` on the VMIDs of the labs, besides the privileges to create, start, stop
and delete them. Without `Sys.Audit` the portal cannot place labs by memory, and it
cannot be sure that no clone runs any more when the answer to a launch was lost.
Without `VM.Audit` it cannot tell a machine that is gone from one that Proxmox hides.
It then deletes and gives up nothing, and leaves the launch or the record to you ("A
launch nobody confirmed" in `docs/CLOUD_BACKENDS.md`). Grant `VM.Audit` on `/vms`, so
that it also covers a machine that is gone: when Proxmox destroys a machine it removes
it from its pool, and removes the grant on its own `/vms/<VMID>`. Check both for the
token that the portal uses, on the Proxmox server:

```bash
# Sys.Audit: run this for every node that runs labs.
pveum user token permissions <user@realm> <token name> --path /nodes/<node>
# VM.Audit: on a lab's machine, and on a VMID in the range that no machine has.
pveum user token permissions <user@realm> <token name> --path /vms/<a lab's VMID>
pveum user token permissions <user@realm> <token name> --path /vms/<an unused VMID>
```

A portal that signs in with a password has `pveum user permissions <user@realm>
--path <path>` instead. The unused number matters: a grant on single machines or
on a pool shows `VM.Audit` on a lab's machine and not on a number that is free.

The preflight and `setup-production.sh` read `.env` as Compose does. A value in
single quotes is literal, apart from `\'` for a quote, so `${NAME}` inside it
stays as written; put secrets that contain `$`, `#`, quotes or spaces in single
quotes. Unquoted and double-quoted values expand `$NAME`, `${NAME}` and
`${NAME:-default}` from earlier lines of the file, then from the environment of
the shell that runs the command, so run the preflight in the same environment
as `docker compose`. Double-quoted values also take the escapes `\n`, `\t`,
`\\`, `\"` and `\$`. A quoted value may span lines; the lines inside it are part
of the value, not settings of their own.

Registration and self-service reset both refuse roster rows with an empty SIS
ID. `init_db` fails immediately on configuration errors instead of retrying as
"Database not ready".

### 3. Configure Templates and Site-Owned Files

```bash
cp templates.example.yaml templates.yaml
cp config/headscale-acl.example.json config/headscale-acl.json
```

Edit the untracked `templates.yaml` to define your VM templates. The
application reads `TEMPLATES_FILE`, which defaults to `templates.yaml`
relative to the app root:

```yaml
deployment_groups:
  - display_name: "Homework 1"
    enabled: true
    uptime_minutes: 240
    extend_time_minutes: 120
    templates:
      - name: "loadbalancer"
        type: "qemu"
        entry_point: true
        memory: 2048
        cores: 2
        template_locations:
          node1: 110
          node2: 210
        storage_locations:
          node1: "local-zfs"
          node2: "local-zfs"
```

Machines belong to a group by being listed under its `templates:`; a group
needs `enabled: true` to be offered. `templates.example.yaml` has complete,
commented groups (individual, two-machine, multi-backend); the keys are
described in the README's "`templates.yaml`" section.

On the operator workstation, copy `scripts/site.env.example` to the
untracked `scripts/site.env` and set the remote host, checkout, Compose,
Headscale, backup, email-domain, and jumpbox values. Exported environment
variables override that file, and operations scripts fail fast when a
required value is missing.

Provision the untracked `data/students_merged.csv` through the roster
changeover workflow. It contains protected student records and live VPN
credentials and must never be committed.

### 4. Set Proper File Permissions

```bash
# Restrict access to sensitive files
chmod 600 .env
chmod 755 scripts/*.sh

# Ensure data directory exists
mkdir -p data backups
chmod 755 data backups
```

## Deployment

### Which Compose files

Name the files of a production host once, in `.env`, as `COMPOSE_FILE`. Then
every command is plain `docker compose`, and backup, migration, start, check and
rollback all mean the same stack.

| Host | `COMPOSE_FILE` |
|---|---|
| builds from the checkout | `docker-compose.prod.yml` |
| runs a release image | `docker-compose.prod.yml:docker-compose.release.yml` |
| cloud keys or a key file (`docs/CLOUD_BACKENDS.md`) | add `:docker-compose.cloud.yml` |
| changes of its own | add `:docker-compose.override.yml` |

For a host that has no such line yet and builds from the checkout:

```bash
grep -q '^COMPOSE_FILE=' .env || printf '\nCOMPOSE_FILE=docker-compose.prod.yml\n' >> .env
```

If the host was started with `-f` options, name those files instead, in the same
order. Once the line is there, never add `-f`: it replaces the whole list, and
`up` then recreates the app without what the other files give it, such as cloud
credentials. Without the line, a bare `docker compose` reads
`docker-compose.yml`, which is the development stack.
(`scripts/backup-database.sh` names `docker-compose.prod.yml` itself. It only
runs a dump inside the database container, which changes no container.)

### Option 1: Using Production Docker Compose (Recommended)

```bash
# Build and start containers
docker compose up -d --build

# Verify containers are running
docker compose ps

# Check logs
docker compose logs -f
```

### Option 2: Using Standard Docker Compose

```bash
# Use the standard docker-compose.yml
docker compose up -d --build

# Note: This uses Flask's development server
# Only use for testing/development
```

### First-Time Setup

After starting the containers, the system will automatically:

1. Initialize the database schema
2. Create the admin account from `ADMIN_LOGIN_ID` and `ADMIN_PASSWORD` (skipped when `SEED_ADMIN_ACCOUNT=false`)
3. Start background VM monitoring

The test student is created only when `SEED_TEST_STUDENT=1`, for the integration
suite. That account has a published password, so in production `init_db` refuses
the setting and stops before it touches the database; remove it from `.env`.

Removing the setting does not remove an account it seeded earlier, for example
before this refusal existed or on a database copied from a test stack. Check for
one and disable it (the default login is `teststudent`, or the value of
`TEST_STUDENT_LOGIN_ID`):

```bash
docker compose exec -T -e PYTHONPATH=/app \
  vm-automation python - <<'PY'
from app import create_app
from app.models import User, db
app = create_app()
with app.app_context():
    user = User.query.filter_by(login_id='teststudent').first()
    if user is None:
        print('no test student account')
    else:
        user.disabled = True
        user.session_version += 1
        db.session.commit()
        print('test student account disabled')
PY
```

This is what `PUT /admin/students/<id>` with `{"disabled": true}` does from an
admin session: the account can no longer sign in, and its open sessions end.

Production startup refuses to seed the admin when `ADMIN_PASSWORD` is
missing, a known default, or shorter than 16 characters. Set a unique password
before starting the stack. If staff sign in with personal accounts listed in
`ADMIN_USERS`, set `SEED_ADMIN_ACCOUNT=false` instead: no generic account is
created and `ADMIN_PASSWORD` is not required. An account that already exists is left as
it is; disable it from another admin session with `PUT /admin/students/<id>`
and `{"disabled": true}`.

### Migrating an existing checkout to this repository

Use this once, when a production host currently runs a checkout of an older
repository and must switch to this one. Do not do it during a King of the Hill
game. Requires the Docker Compose v2 plugin (`docker compose`, not
`docker-compose`).

**Keep the compose project.** Compose derives the project name, and therefore
the database volume name, from the checkout directory name. Keep the existing
directory (for example `/opt/lab-playground`) and switch its remote in place.
If you must use a different directory, set `COMPOSE_PROJECT_NAME=<old-name>`
in `.env` first. Otherwise Compose creates a **new, empty database volume** and
the site appears to have lost all its data.

**1. Back up operator files and the database** to a private directory:

```bash
cd /opt/lab-playground
install -d -m 700 /root/backups/cutover
cp -p templates.yaml data/students_merged.csv config/headscale-acl.json \
  /root/backups/cutover/
scripts/backup-database.sh
git rev-parse --short HEAD    # rollback target
```

**2. Add the new `.env` keys first**, before fetching any compose file that
requires them:

- `SITE_NAME`, `SITE_BRAND_TAG`, `SITE_ORG`, `TEMPLATES_FILE`: the current
  site's values;
- `VPN_LOGIN_SERVER`: the full login server **including its scheme**, for
  example `https://vpn.example.edu`. A bare hostname is rendered into the
  student instructions as-is and will not work with `--login-server`;
- `SITE_DOMAIN` and `ACME_EMAIL`: consumed by Caddy;
- `PROXMOX_VERIFY_SSL`: the new default verifies the certificate. Keep
  `false` (or set `PROXMOX_CA_BUNDLE`) only if the cluster uses a
  self-signed certificate;
- `SELF_SERVICE_PASSWORD_RESET=true` only if the site wants the old
  behavior (see the warning in the environment section);
- `PASSWORD_RESET_TOKEN_TTL_MINUTES` only to change the 60-minute lifetime of
  admin-issued reset links;
- `TRUSTED_PROXY_HOPS` is preset to `1` by `docker-compose.prod.yml`; do not
  set it unless the app is exposed without Caddy;
- `COMPOSE_FILE=docker-compose.prod.yml` ("Which Compose files" above).

Then check the file:

```bash
python3 scripts/preflight_env.py .env
```

Fix everything it reports before continuing.

**3. Switch the remote and take the code:**

```bash
git remote rename origin old-origin
git remote add origin <new-repository-url>
git fetch origin
git checkout -f -B main origin/main
```

**4. Restore operator files.** The new repository does not track them, and
the container runs as uid 1000, so the catalog must be world-readable:

```bash
cp -p /root/backups/cutover/templates.yaml templates.yaml
cp -p /root/backups/cutover/students_merged.csv data/students_merged.csv
mkdir -p config
cp -p /root/backups/cutover/headscale-acl.json config/headscale-acl.json
chmod 644 templates.yaml
```

**5. Start and verify:**

```bash
docker compose up -d --build
docker compose ps
curl -fsS https://<SITE_DOMAIN>/health
docker compose exec vm-automation \
  python -c "from app.config import proxmox_tls_verify as v; print(v())"
```

The last command prints the effective Proxmox TLS verification setting
(`True`, `False`, or the CA bundle path); confirm it is what you intend. Log in
as an administrator and confirm the existing deployment groups, students and
VMs are present. If they are not, you started with the wrong project name:
`docker compose down`, fix the directory or `COMPOSE_PROJECT_NAME`, and
start again. To roll back, restore the old remote and the rollback commit and
rebuild.

### Redeploy an Existing Production Host

Run this procedure from the checkout directory, for example
`/opt/lab-playground`.

Do not redeploy during a King of the Hill game. The restart drops every
Server-Sent Events stream and restarts the scoring loop.

**1. Back up the database first.** Keep the rollback commit with it. The host's
`.env` must name its Compose files ("Which Compose files" above).

```bash
cd /opt/lab-playground
grep '^COMPOSE_FILE=' .env
scripts/backup-database.sh
git rev-parse --short HEAD    # write this down; it is the rollback target
```

The script writes
`/root/backups/vmdatabase-YYYYMMDD-HHMMSS.sql.gz`. It rejects incomplete
dumps before publishing the file.

**One-time configuration cutover:** releases before the site-configuration
cutover tracked the real `templates.yaml`. The cutover removes that tracked
file, so save every operator file outside the checkout **before** merging:

```bash
install -d -m 700 /root/backups/site-config-cutover
cp -p templates.yaml data/students_merged.csv config/headscale-acl.json \
  /root/backups/site-config-cutover/
```

Before the merge, add the deployment's current values for all new keys to
the existing untracked `.env`. **Do this before pulling a compose file:**
`docker-compose.prod.yml` uses `${VAR:?}` for required keys, so Compose
aborts with a clear error if a new required key is not yet in `.env`.

```bash
TEMPLATES_FILE=templates.yaml
SITE_NAME=<current-site-name>
SITE_BRAND_TAG=<current-brand-tag>
SITE_ORG=<current-footer-organization>
VPN_LOGIN_SERVER=<current-vpn-login-scheme-and-host>   # e.g. https://vpn.example.edu
SITE_DOMAIN=<current-public-domain>
ACME_EMAIL=<current-acme-email>
```

Do not substitute the neutral example values for an existing site's values.
Keep the existing strong `ADMIN_PASSWORD`.

**2. Let the portal finish what it is doing, and stop it.** Do this for every
planned change of the image, a rollback included, and for a purge or a term
changeover. The portal is down from here to step 5.

**From a release that has `scripts/list_unsettled.py`:**

1. While the portal serves, run the list until it exits with status 0:

   ```bash
   docker compose exec -T vm-automation python scripts/list_unsettled.py
   ```

2. Stop the portal, and run it again in a one-off container of the same image,
   to catch what began between the look and the stop:

   ```bash
   docker compose stop vm-automation
   docker compose run --rm -T vm-automation python scripts/list_unsettled.py
   ```

3. Status 0: take the new code, below. Anything else: start the same image again
   (`docker compose start vm-automation`), wait, and go back to 1.

It prints one line for each launch or destroy that runs or is not confirmed, for
each machine that may have been started without a record, and for each King of
the Hill game that is being deployed. Exit status 0: nothing; 1: something, so
leave the portal running until it has settled that; 2: the database could not be
read, so nothing is known. Neither 1 nor 2 allows the change. It only reads.

A launch that is not confirmed is settled by the portal itself, usually within
half an hour; staff clear one that cannot be on the machines page
(`docs/CLOUD_BACKENDS.md`, "A launch nobody confirmed"). A game that stays
"being deployed" after the portal was restarted is not being worked on: press
"Force reset" on its page.

**From an earlier release** (2.3.x and before), which has no such script:

1. Close the portal to new requests. This stops the bundled proxy; requests that
   are under way go on in the app. With a proxy of your own, block every request
   that changes something there instead.

   ```bash
   docker compose stop caddy
   ```

2. Run this until every count is 0, and then wait two more minutes for destroys
   that are under way. A launch that was cut off earlier keeps its count for up
   to 15 minutes:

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

3. `docker compose stop vm-automation`, and run the query once more. A count
   above 0: `docker compose start vm-automation`, wait, and go back to 2. The
   `docker compose up -d` of step 5 opens the portal again.

A game that stays `deploying` because the portal was once restarted under it is
not being worked on: `docker compose start caddy`, press the force reset button
on its page, and begin again.

**Then take the new code and build its image.** A release image is not built
here: "Running a released image" below.

```bash
git fetch origin
git merge --ff-only origin/main
```

On the first cutover only, restore the catalog as an untracked file:

```bash
cp -p /root/backups/site-config-cutover/templates.yaml templates.yaml
```

```bash
docker compose build vm-automation
```

**3. Run every migration the release needs, from the new image, before the
new code starts.**
Each one is idempotent, so a re-run is safe and reports what it skipped.
Adding a column does not break the old code, so this order is correct.
Skipping one is not safe: `db.create_all()` never adds columns to an existing
table, and the new code reads `users.session_version` and the
`vm_records.deletion_*` columns on every request and expiry pass.
`migrate_add_password_reset_tokens.py` adds a new table the old code never
reads; `db.create_all()` at startup would also create it, but run it here so
the schema is complete before the new code serves its first reset link. On a
table an earlier release created it also makes `user_id` unique, first
deleting all but each student's newest link (the ones a newer link had
already retired, or that the old issuance race left live).
`migrate_add_coordination_tables.py` adds the tables that hold node-memory
and VMID reservations, the VMID high-water mark and reset-failure counts, and
seeds their lock rows. The old code never reads them; the new code would also
create them at startup, but run it here so the first deploy after the
restart does not race to create the lock rows. The tables start empty: any
reservation the old process held disappears with it, exactly as on every
restart before this release.

`migrate_add_alert_outbox.py` adds the `alert_outbox` table. The new expiry
loop writes deletion-failure and orphan-reaped alerts there and delivers them
from it, so the table must exist before the new code's first expiry pass.

`migrate_add_vlan_layout_record.py` adds the `vlan_layout_record` table,
which holds the `VLAN_BANDS` layout the stored student pairs were numbered
under, and seeds it. While student pairs are stored it needs that layout,
`--bands '<pre-upgrade layout>'` or `--site-env <pre-upgrade site.env>`
(`docs/INTERNAL_VLAN_ROLLOUT.md`, section 2), and the new code refuses to
start until it is seeded. On a database without student pairs it may run
without one; the new code then records its configured layout on its first
start. After that, startup refuses a changed layout while student pairs are
stored (`docs/JUMPBOX.md`, "Address plan"). It runs after the schema
migrations below, followed by `accept_vlan_layout.py`, which reads
`vm_records` through the new code's model and so fails until
`migrate_add_staff_managed.py` has added `vm_records.staff_managed`.

`migrate_add_vm_backend.py` adds `backend`, `provider_id`, `deployment_id`
and `network_slot` to `vm_records`, plus an index on `deployment_id`.
Existing rows become `backend='proxmox'` through the column default. The new
code reads these columns for every record it creates, extends or destroys,
so they must exist before it starts; the old code ignores them.

`migrate_add_protected_vlans.py` adds the `protected_vlans` table, the group
and KOTH internal VLANs that `apply_headscale_policy.sh --apply` verified on the
jumpbox and in the Headscale policy. The new code reads it on every VLAN
allocation and every Proxmox group or KOTH deployment; the old code ignores it.

`migrate_add_vm_lab_network.py` adds `lab_address` (indexed), `start_wave`
and `ready_check` to `vm_records`, all nullable, and the
`lab_network_activation` table. Run it even when `LAB_FIXED_HOSTS` is unset:
the new code reads the schema for ordinary deployments too. The old code
ignores the additions, and its inserts leave the new columns empty.

`migrate_add_deploy_order.py` adds `deploy_tier` and `replaced_at` to
`vm_records`, both nullable, and the `backend_health`, `deploy_order_events` and
`launch_claims` tables. Run it even when the catalog has no
`deploy_order`: the new code reads the columns for every machine. The old code
ignores the additions, and its inserts leave the new columns empty.

`migrate_add_lab_jobs.py` adds `networks`, `address_hidden` and `catalog_name`
to `vm_records`, all nullable, the `lab_jobs` and `lab_job_steps` tables, which
hold the launches and destroys the portal runs, and the `lab_terminals`,
`lab_terminal_lines` and `lab_terminal_hides` tables with the text that people read
about each lab. The old code ignores them,
and its inserts leave the new columns empty. It waits at most five seconds for a
lock and adds columns without copying the table, so run it with the old portal
stopped. Afterwards the portal refuses to start while a column is missing, and
names the migration to run. The new `purge_roster.sql` needs the `CREATE
TEMPORARY TABLES` right.

`migrate_koth_flag_submission_index.py` repairs `koth_flag_submissions` where
`db.create_all()` built its one-accept-per-team index as a plain
`UNIQUE(flag_id, team_id)`; on such a table a team's second wrong flag guess
returns 500. **Run it between games.** The repair copies the table
(`ALGORITHM=COPY, LOCK=SHARED`): reads continue, flag submissions wait until
the copy ends. Measured on MySQL 8.0: 0.3 s for 2,000 rows, 0.6 s for 20,000,
2.3 s for 200,000, 17 s for 1,000,000 (a 22-team game produces a few thousand).
It refuses while a KOTH game is active (exit 2) unless given `--during-game`,
and does nothing on a table that is already correct.

The migrations run in one-off containers of the **new** image
(`docker compose run --rm`), so every script runs with the code it was
written for. Never `exec` them in the running container: the old image lacks
the new scripts, and a new script copied into it imports modules the old
release does not have.

Pre-check, which changes nothing and prints the row count and the change the
KOTH index repair would make:

```bash
docker compose run --rm -T vm-automation \
  python scripts/migrate_koth_flag_submission_index.py --check
```

Then run every migration. The subshell stops at the first one that fails;
go on only after it prints `migrations: ok`. (Keep it a plain subshell:
bash ignores `set -e` inside one that is followed by `&&` or `||`.)

```bash
(
  set -e
  for migration in migrate_koth_claim_mode.py migrate_add_session_version.py \
                   migrate_vm_deletion_retry.py migrate_add_password_reset_tokens.py \
                   migrate_add_coordination_tables.py migrate_add_alert_outbox.py \
                   migrate_add_vm_backend.py migrate_add_protected_vlans.py \
                   migrate_koth_flag_submission_index.py migrate_add_staff_managed.py \
                   migrate_add_vm_lab_network.py \
                   migrate_add_deploy_order.py migrate_add_lab_jobs.py; do
    docker compose run --rm -T vm-automation python scripts/$migration
  done
  echo "migrations: ok"
)
```

**Upgrading from a release before 2.0.0** (one that read
`JUMPBOX_VLAN_BANDS`), seed the layout record with the pre-upgrade layout
and dry-run the accept, which needs the migrations above. The pre-upgrade
layout and the new `VLAN_BANDS` are described in
`docs/INTERNAL_VLAN_ROLLOUT.md`, section 2:

```bash
docker compose run --rm -T vm-automation \
  python scripts/migrate_add_vlan_layout_record.py --bands '<pre-upgrade layout>' \
  && docker compose run --rm -T vm-automation python scripts/accept_vlan_layout.py
```

The dry run lists every student network that moves and exits non-zero on a
blocker. Any entry network in the list means the new `VLAN_BANDS` is wrong:
stop and fix it. Otherwise record the new layout:

```bash
docker compose run --rm -T vm-automation python scripts/accept_vlan_layout.py --apply
```

**If upgrading to multi-machine lab support**, update the jumpbox scripts on
every site with a jumpbox. For fixed addresses or lab DNS, set
`LAB_FIXED_HOSTS` in the jumpbox's `scripts/site.env` (for example `10-29`)
and dry-run first. If the dry run lists leases to retire or an internal
`JUMPBOX_DHCP_RESERVATIONS` entry uses a host in the range, follow
[the `static_mac` migration](MULTI_MACHINE_LABS.md#moving-from-a-static_mac-reservation)
and destroy the affected labs before applying.

On every jumpbox, run `jumpbox_configure.sh --apply` to install VLAN-scoped
DHCP ranges. The apply tests the full candidate dnsmasq configuration before
writing and restores the files and leases if dnsmasq does not return under
a new PID. If enabling fixed addresses, set the same range in the portal's
`.env` after the jumpbox applies, then dry-run and apply
`scripts/accept_lab_network.py` with the printed fingerprint in a one-off
container of the new image. Use a separate read-only token with `Sys.Audit`
on `/` and `VM.Audit` on `/vms`; do not widen the portal token. See the
[activation instructions](MULTI_MACHINE_LABS.md#upgrade-and-activation)
for `docker compose run -e` and the audit variables.

Keep the new catalog entries unavailable until activation (when needed) and
the site checks pass.

**4. Check the catalog with the new image**, which may refuse what the old one
accepted:

```bash
docker compose run --rm -T vm-automation python -c \
  'from app.template_manager import load_template_config; load_template_config(); print("catalog: ok")'
```

**5. Start.** Confirm that the host has enough free memory and CPU for the stack
and the expected class load.

```bash
free -m
docker compose up -d
```

**6. Verify.** All five checks must pass.

```bash
docker ps --format '{{.Names}}\t{{.Status}}'      # all three healthy
docker compose logs --tail=25 vm-automation
curl -s https://lab.example.edu/auth/health      # {"status":"ok",...}
curl -s -o /dev/null -w '%{http_code}\n' https://lab.example.edu/api/labs  # 401
curl -s -o /dev/null -w '%{http_code}\n' https://lab.example.edu/koth/api/_diag  # 401
```

The last two must be `401`. A `200` means an authenticated route is open to
anyone.

With a cloud backend enabled, also run the one-VM check in
[`docs/CLOUD_BACKENDS.md`](CLOUD_BACKENDS.md) ("Configure and validate the
portal", step 6): router start, a private address in the slot, destroy, and
an empty inventory.

For an authenticated check without a password, drive the app's own test
client inside the container. `PYTHONPATH=/app` is required, because the
script does not live in the application directory. Pick an **enabled** admin:
a disabled account (for example the built-in `admin` after it is disabled)
is correctly refused with `401`, which would look like a failed deploy.

```bash
docker compose exec -T -e PYTHONPATH=/app \
  vm-automation python - <<'PY'
from app import create_app
from app.models import User
# create_app() starts no background work, so no second scorer beside the server.
app = create_app()
with app.app_context():
    admin = User.query.filter_by(is_admin=True, disabled=False).first()
c = app.test_client()
with c.session_transaction() as s:
    s['user_id'] = admin.id
    s['session_version'] = admin.session_version
print('_diag', c.get('/koth/api/_diag').status_code)   # 200
print('labs ', c.get('/api/labs').status_code)         # 200
PY
```

For TCP readiness, add the portal's tailnet IP to
`JUMPBOX_TAILNET_STAFF_IPS` in `scripts/site.env` and run
`scripts/apply_headscale_policy.sh --apply` with the portal running. It
installs the staff IP on the jumpbox and applies and verifies the Headscale
policy. Verify a connection from inside the portal container to a listening
port on a test guest's internal address, and verify that guests cannot
reach any TCP port on the portal's tailnet address. Follow the
[TCP readiness network path](MULTI_MACHINE_LABS.md#tcp-readiness-network-path).

**7. Roll back** if any check fails. First drain the newer release, as in step 2:
`list_unsettled.py` while it serves, stop it, `list_unsettled.py` again.

**Rolling back to a release without jobs.** Every release before this one has no
`lab_jobs`: a destroy that was cut short is not continued, and its lab stays
listed. So drain before you stop it, and follow "Turn it off or roll back"
in `docs/CLOUD_BACKENDS.md` if the catalog used `deploy_order`. The database
stays: the old code ignores the added tables and columns, and its own inserts
leave the columns empty. An emergency rollback without the drain leaves:

- **A destroy that had begun.** Part of the lab is gone. The other machines run
  on, and the older version lists them until somebody destroys them or their time
  is up. The job stays in `lab_jobs`, which the older version ignores. **When the
  newer release returns, it goes on with that destroy** and deletes the rest of
  the launch, even if people have used it meanwhile. Only exactly those machines
  are deleted: the record, the VMID and the launch are compared.
- **A launch that was running.** Machines may exist without a record. An older
  version does not know `launch_claims`, so it neither shows nor removes them
  before their end time. The newer release finds them when it returns.

Before rolling back to a release without multi-machine lab support:

1. **Disable:** remove groups using `address`, `dns`, `start_after` or `ready`
   from the catalog on the running new image. `enabled: false` does not
   prevent a direct launch on the old release.
2. **Drain and fence:** block new launch requests at the ingress, including
   admin launches, without interrupting in-flight requests. Wait for those
   deploys to finish, for both counts in the portal database to be zero, and
   for the portal to import both pending survivor files (step 4), so that
   neither exists: the older release would import them without their fixed
   addresses. Then stop `vm-automation` and check both files once more.

   ```sql
   SELECT COUNT(*) FROM vmid_reservations;
   SELECT COUNT(*) FROM node_memory_reservations;
   ```

3. **Switch:** record the counts and check the files in step 4 before using
   the previous image digest (or previous commit for a checkout that builds
   its own image).
4. **Keep:** retain the database and `data/`, including the additive schema
   and activation row. Leave the jumpbox on the new scripts; an older
   `jumpbox_configure.sh --apply` reinstates untagged DHCP ranges. Keep
   the lab-hosts file if the count below is nonzero or if
   `grep -c '"lab_address"' <file>` finds entries in either pending survivor
   file (`data/untracked-survivors.jsonl` or `data/untracked-survivors.jsonl.importing`).
   An unreadable file is not a zero count. See
   [Multi-machine labs: Rollback](MULTI_MACHINE_LABS.md#rollback).

   ```sql
   SELECT COUNT(*) FROM vm_records
   WHERE destroyed = 0 AND (lab_address IS NOT NULL OR start_wave IS NOT NULL);
   ```

For a checkout that builds its own image, with the portal stopped, switch the
code and rebuild:

```bash
git checkout <rollback-commit>
docker compose build vm-automation
docker compose up -d
```

Only if a migration must also be undone, restore the backup before the `up -d`:

```bash
docker compose up -d db
gunzip -c /root/backups/vmdatabase-YYYYMMDD-HHMMSS.sql.gz | \
  docker compose exec -T db \
  sh -c 'exec mysql -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE"'
```

A release image: set `LAB_PLAYGROUND_VERSION` back, then
`docker compose pull vm-automation` and `docker compose up -d`.

**A rollback from 2.0.0 to 1.1.0 is not a code rollback alone.** Follow
`docs/INTERNAL_VLAN_ROLLOUT.md`, section 8, item 5: drain the staff-only
(`admin_only`) labs and switch to a catalog without `admin_only` groups
first, keep the migrated database (no restore) and `data/`, and restore
`JUMPBOX_VLAN_BANDS` in `.env` and `scripts/site.env`. Within one major
version, where a release's migrations only add columns, indexes and tables,
the old code ignores them: a code rollback alone is sufficient, and the
database restore is only for a migration that changes existing data. In
every case leave the survivor files in `data/` where they are; the steps
below say when to drain them. The old
code does not deliver alerts still queued in `alert_outbox`
(`SELECT * FROM alert_outbox WHERE status = 'pending'`), so read those by hand
after a rollback.

**A rollback to a release before multi-backend support (v1.0.0) is safe only
while nothing on a cloud depends on the new code.** The old code reads every
record as a Proxmox guest and never destroys a cloud machine. A cloud
survivor recorded during a database outage exists **only** in the
failed-deploy survivor files, with no `vm_records` row: v1.0.0 rejects such a
line as corrupt and moves it to `.corrupt`, which no release imports, and
builds before v1.0.0 ignore the files. A clean record query alone therefore
does not prove the rollback safe. Run both checks **before** checking out
the old release:

1. **No live cloud records.** Only `proxmox` may be listed. Otherwise tear
   the clouds down first (`docs/CLOUD_BACKENDS.md`, "Teardown and incident
   response").

   ```bash
   docker compose exec -T db \
     sh -c 'exec mysql -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE" -e \
     "SELECT backend, COUNT(*) FROM vm_records WHERE destroyed = 0 GROUP BY backend"'
   ```

2. **No cloud survivor lines.** `.jsonl` and `.importing` must each be absent
   or hold only Proxmox lines (a line without `backend` is a Proxmox guest).
   The check runs in a one-off container of the current image, so it works
   whether the app is running or stopped, and honours
   `UNTRACKED_SURVIVORS_FILE`. It prints `OK` and exits 0 when safe; otherwise
   it lists each blocking line and exits 1. A line it cannot parse blocks too,
   because it may describe a cloud machine.

   ```bash
   docker compose run --rm --no-deps -T vm-automation \
     python - <<'PY'
   import json, os
   from app.config import untracked_survivors_file
   path = untracked_survivors_file()
   blocking = []
   for name in (path, path + '.importing'):
       if not os.path.exists(name):
           continue
       with open(name, encoding='utf-8', errors='replace') as handle:
           for number, line in enumerate(handle, 1):
               if not line.strip():
                   continue
               try:
                   backend = json.loads(line).get('backend') or 'proxmox'
               except (ValueError, AttributeError):
                   backend = 'unparseable'
               if backend != 'proxmox':
                   blocking.append(f'{name}:{number}: backend={backend}')
   print('\n'.join(blocking) or 'OK: no cloud survivor lines')
   raise SystemExit(1 if blocking else 0)
   PY
   ```

**If the survivor check lists a line, drain the files first.** Only the new
release can import those lines and destroy their machines:

1. Run the new release with the database up and that cloud still in
   `ENABLED_BACKENDS`, with its credentials. If you already disabled the
   cloud, enable it again and restart the app.
2. Let the import and expiry run. The app imports pending lines at startup
   and on every expiry pass (once a minute) as already-expired records, and
   the expiry loop destroys their machines. Do not delete or edit the files
   by hand.
3. Re-run both checks until the survivor check prints `OK` and the record
   query lists only `proxmox`. A cloud record that stays is a machine the
   portal could not destroy; resolve it by the teardown procedure.

Then stop the app (`docker compose stop
vm-automation`), so no deploy can record a new survivor, and run both checks
once more before the rollback in step 7.

A build before v1.0.0 never reads the survivor files (see
[Failed-deploy survivors](#failed-deploy-survivors-recorded-during-a-database-outage)).
After rolling back to one, check them on the host. Thanks to the checks
above, any line still in them is a Proxmox guest:

```bash
ls -l data/untracked-survivors.jsonl data/untracked-survivors.jsonl.importing \
      data/untracked-survivors.jsonl.corrupt 2>/dev/null
cat data/untracked-survivors.jsonl data/untracked-survivors.jsonl.importing 2>/dev/null
```

`.jsonl` holds lines not yet imported. `.importing` holds lines that an
import took over but did not finish, usually because the database was down.
Both can list the same guest. Each line names one guest that may still be
running with no `vm_records` row, so the old code's expiry loop never
destroys it. Choose one of these:

- **Redeploying the new release soon:** leave both files. It imports them
  at startup, skips any vmid that already has a live record, and its
  expiry loop destroys the rest.
- **Staying on the old release:** for each line, find the guest in Proxmox
  by `vmid` and `node`. Remove it by hand only if its name and type match
  the line; the old code may have given that vmid to a new guest since.
  Then delete `.jsonl` and `.importing`, so a later upgrade does not import
  stale lines. The orphan reaper may remove such guests after their
  `Expires:` time plus grace, but do not rely on it.
- **A line in `.corrupt`** is imported by no release. Check each one by hand
  as in [Failed-deploy survivors](#failed-deploy-survivors-recorded-during-a-database-outage);
  for a line naming `aws` or `gcp`, find the machine in that cloud by its
  site tag or label and vmid (`docs/CLOUD_BACKENDS.md`, "Teardown and
  incident response"), before or after the rollback.

The `.lock` and `.import.lock` files beside them are empty lock files. They
are harmless, and can be deleted whenever the app is stopped.

### The whole sequence on a Google Cloud only site

This is the upgrade from a 2.3.x checkout with `ENABLED_BACKENDS=gcp`, in one
piece. `.env` has `COMPOSE_FILE=docker-compose.prod.yml:docker-compose.cloud.yml`
with a service account key file, or `COMPOSE_FILE=docker-compose.prod.yml` with
the metadata server. There are no Proxmox privileges to grant.

```bash
cd /opt/lab-playground
grep -E '^(COMPOSE_FILE|ENABLED_BACKENDS)=' .env
scripts/backup-database.sh
git rev-parse --short HEAD                  # the rollback commit

# Close the portal and let it finish.
docker compose stop caddy
docker compose exec -T db sh -c \
  'MYSQL_PWD="$MYSQL_PASSWORD" exec mysql -u"$MYSQL_USER" "$MYSQL_DATABASE"' <<'SQL'
SELECT 'vmid reservations' AS still_open, COUNT(*) AS n
  FROM vmid_reservations WHERE expires_at > UNIX_TIMESTAMP()
UNION ALL SELECT 'node memory reservations', COUNT(*)
  FROM node_memory_reservations WHERE expires_at > UNIX_TIMESTAMP()
UNION ALL SELECT 'games being deployed', COUNT(*)
  FROM koth_games WHERE status = 'deploying';
SQL
# Every count 0, and two minutes later:
docker compose stop vm-automation
# The same query once more. Still 0: go on.

# Take the new release and migrate.
git fetch origin
git merge --ff-only origin/main
docker compose build vm-automation
docker compose run --rm -T vm-automation python scripts/migrate_add_deploy_order.py \
  && docker compose run --rm -T vm-automation python scripts/migrate_add_lab_jobs.py \
  && echo "migrations: ok"                  # go on only after this line
docker compose run --rm -T vm-automation python -c \
  'from app.template_manager import load_template_config; load_template_config(); print("catalog: ok")'

docker compose up -d
docker compose ps                           # all three healthy
curl -s https://lab.example.edu/auth/health
```

From an older release than 2.3.x, run the migrations of step 3 above instead of
these two. Then sign in, launch a lab, and destroy it.

To go back:

```bash
cd /opt/lab-playground
docker compose exec -T vm-automation python scripts/list_unsettled.py   # until status 0
docker compose stop vm-automation
docker compose run --rm -T vm-automation python scripts/list_unsettled.py
git checkout <rollback-commit>
docker compose build vm-automation
docker compose up -d
```

If the catalog used `deploy_order`, follow "Turn it off or roll back" in
`docs/CLOUD_BACKENDS.md` before you stop the portal. The database stays.

### Running a released image

The redeploy above builds the image from the checkout, and it stays the
default. A host can instead run a published release image,
`ghcr.io/ragnar-security/lab-playground:X.Y.Z`, through the
`docker-compose.release.yml` override. The override replaces only the app's
build with that image; everything else comes from `docker-compose.prod.yml`.
It needs Docker Compose 2.24.0 or later. The release's version is then the
rollback target. A host without a checkout uses the release's deploy bundle
instead; its `DEPLOY-FROM-RELEASE.md` has the steps.

To switch to a release image, or to a newer one:

1. Do steps 1 and 2 of the redeploy above: back up, let the portal finish and
   stop it. Build nothing.
2. Check out the release tag, so that the compose files and migrations match the
   image:

   ```bash
   git fetch --tags origin
   git checkout vX.Y.Z
   ```

3. Set these two lines in `.env`. Edit a `COMPOSE_FILE` line that is there
   already, and keep its cloud override and other files in the list:

   ```bash
   COMPOSE_FILE=docker-compose.prod.yml:docker-compose.release.yml
   LAB_PLAYGROUND_VERSION=X.Y.Z
   ```

4. Check who built the image, and pull it:

   ```bash
   gh attestation verify oci://ghcr.io/ragnar-security/lab-playground:X.Y.Z \
     -R Ragnar-Security/Ragnar-Lab-Playground \
     --signer-workflow Ragnar-Security/Ragnar-Lab-Playground/.github/workflows/release.yml \
     --source-ref refs/tags/vX.Y.Z
   docker compose pull vm-automation
   ```

5. Go on with steps 3 to 6 of the redeploy. `/auth/health` then answers
   `"version": "X.Y.Z"` and the commit as `"revision"`; a source build reports
   `"revision": null`.

`LAB_PLAYGROUND_VERSION` may pin the digest too (`X.Y.Z@sha256:<digest>`, from
the release notes); the preflight refuses a moving tag such as `latest`. To roll
back, drain and stop the same way, set `LAB_PLAYGROUND_VERSION` back, then
`docker compose pull vm-automation` and `docker compose up -d`.

**On such a host, never add `-f`.** `-f docker-compose.prod.yml` alone gives the
app its `build:` back: `up --build` then builds from the checkout, and a plain
`up -d` switches to whatever locally built image is still on the host.

### Watch a King of the Hill game

`GET /koth/api/_diag` is admin-only and reports live numbers. Read it during
a game, not after.

| Field | Meaning | Act when |
|---|---|---|
| `tick.overruns` | Scoring passes that took longer than their own interval | Above 0. APScheduler drops runs and reports nothing useful. Raise `scan_interval_sec`, or use `beacon` claim mode. |
| `tick.max_sec` | Longest pass so far | Approaches `scan_interval_sec` |
| `events.subscribers` | Open scoreboard streams | Compare with the number of students |
| `events.total_dropped_frames` | Frames a slow client lost | Above 0 for a long period |
| `db_pool.checked_out` | Database connections in use | Approaches 100 |
| `game.boxes_without_ip` | Boxes with no address yet | Above 0 after the boxes have booted. Nothing can probe or claim those. |

## Post-Deployment Verification

### 1. Health Check

```bash
# Check container health
docker ps

# Verify the public endpoint through Caddy
curl https://lab.example.edu/auth/health

# Expected output: {"status":"ok",...}
```

The application container exposes port 5000 only to the Compose network.
Caddy is the public entry point on ports 80 and 443.

### 2. Application Access

Open a web browser and navigate to:
```
https://lab.example.edu
```

Login with the admin credentials and verify:
- [ ] Login works correctly
- [ ] **my labs** loads
- [ ] A test lab launches and reaches **up**
- [ ] It can be destroyed
- [ ] The staff pages (machines, people, settings) load, and settings shows no catalog errors
- [ ] Background expiration checker is running

### 3. Database Verification

```bash
# Connect to database
docker exec -it mysql-db-prod mysql -u root -p

# Verify tables
USE vmdatabase;
SHOW TABLES;
SELECT * FROM users;
SELECT * FROM vm_records LIMIT 5;
```

### 4. Log Verification

```bash
# Check application logs
docker logs proxmox-vm-automation-prod

# Check for errors
docker logs proxmox-vm-automation-prod 2>&1 | grep -i error

# Check database logs
docker logs mysql-db-prod
```

## Monitoring and Maintenance

### Log Management

Logs are automatically rotated (max 10MB per file, 3 files retained).

```bash
# View real-time logs
docker compose logs -f vm-automation

# View last 100 lines
docker compose logs --tail=100 vm-automation

# Export logs for analysis
docker logs proxmox-vm-automation-prod > app-logs-$(date +%Y%m%d).log
```

### Failed-deploy survivors recorded during a database outage

A failed deploy can leave a guest that cleanup could not delete. Normally the
app records it as an already-expired VM and the expiry loop destroys it. If
the database is down at that moment, the app appends the guest (vmid, node,
name, type, owner and reason, no credentials) to
`data/untracked-survivors.jsonl`, mode 0600. `UNTRACKED_SURVIVORS_FILE`
overrides the path. The file must stay on the persistent `data/` mount, and
`data/` must be writable by uid 1000. The deploy still fails, and the guest's
admission reservation stays held until its lease runs out.

At startup and on every expiry pass, the app imports pending lines into the
database once it answers. It skips vmids that already have a live record,
then deletes the file. If the database is still down, the file is left for
the next pass. A line that cannot be parsed is logged and moved to
`data/untracked-survivors.jsonl.corrupt`. Check each of those guests in
Proxmox by hand, and delete its line once the guest is gone. Until then no lab
can use the fixed address (`lab_address`) that the line names, and no lab with
fixed addresses can start at all if a cut-off line may have named one. To find
the guest of a cut-off line, compare the guests in Proxmox with the live records
on the machines page; the failed deploy is in the portal log. A log line saying the guests are `UNTRACKED` means the
file could not be written either. Until someone removes those guests, only
the orphan reaper (after their `Expires:` time plus grace) will.

Appends and the import hold `flock` locks on the sidecar files
`data/untracked-survivors.jsonl.lock` and `.import.lock`, so no line is lost
between processes. Only one process imports at a time; another one skips
that pass. While an import runs, its lines sit in
`data/untracked-survivors.jsonl.importing`.

### Resource Monitoring

```bash
# Monitor container resource usage
docker stats

# Check disk usage
df -h /var/lib/docker
du -sh /opt/lab-playground/data
```

### Database Maintenance

```bash
# Optimize database tables (run monthly)
docker exec mysql-db-prod mysql -u root -p -e "
USE vmdatabase;
OPTIMIZE TABLE vm_records;
OPTIMIZE TABLE users;
"

# Check database size
docker exec mysql-db-prod mysql -u root -p -e "
SELECT table_schema AS 'Database', 
       ROUND(SUM(data_length + index_length) / 1024 / 1024, 2) AS 'Size (MB)'
FROM information_schema.tables 
WHERE table_schema = 'vmdatabase'
GROUP BY table_schema;
"
```

### Updates and Upgrades

Follow "Redeploy an Existing Production Host" above for every update. Never
`git pull` and rebuild under a running portal: that cuts off launches and skips
migrations.

## Backup and Recovery

### Automated Database Backups

Run the production backup script from the checkout:

```bash
cd /opt/lab-playground
scripts/backup-database.sh
```

It dumps MySQL through `docker compose exec -T db`, verifies the
`mysqldump` completion trailer, and then publishes
`/root/backups/vmdatabase-YYYYMMDD-HHMMSS.sql.gz`. It removes only matching
dumps older than `RETENTION_DAYS`, which defaults to 14 days. It never
removes other files.

Install the repository's systemd units for the daily 07:30 UTC backup. The
service reads `COMPOSE_DIR`, `BACKUP_DIR`, and `RETENTION_DAYS` from
`/etc/default/vm-automation-backup`; copy the example and set `COMPOSE_DIR` to
your checkout:

```bash
install -m 600 scripts/systemd/vm-automation-backup.env.example /etc/default/vm-automation-backup
$EDITOR /etc/default/vm-automation-backup   # set COMPOSE_DIR
cp scripts/systemd/vm-automation-backup.service scripts/systemd/vm-automation-backup.timer /etc/systemd/system/ && \
  systemctl daemon-reload && \
  systemctl enable --now vm-automation-backup.timer
```

### Backup Important Files

Back up every operator-owned file, not only `.env`. The catalog, the
Headscale ACL, and the roster (which holds live VPN credentials) are untracked
and exist nowhere else. Keep the archive private.

```bash
# Create full backup (umask keeps the archive owner-only)
( umask 077 && tar -czf backup-$(date +%Y%m%d).tar.gz \
    .env \
    templates.yaml \
    config/headscale-acl.json \
    data/students_merged.csv \
    $(find data -maxdepth 1 -name 'untracked-survivors.jsonl*' ! -name '*.lock') \
    scripts/site.env \
    /root/backups/ )

# Store backup securely off-server
scp backup-*.tar.gz backup-server:/backups/proxmox-vm-automation/
```

Omit `scripts/site.env` if that file lives on a separate workstation. Do not
use `data/` wholesale unless you also want application-generated files. The
failed-deploy survivor files are in the archive because each line names a
guest that may still run with no record; on the host, leave them in `data/`
through an upgrade, a rollback and a database restore (see
[Failed-deploy survivors](#failed-deploy-survivors-recorded-during-a-database-outage)).

### Recovery Procedure

```bash
cd /opt/lab-playground

# Stop the application, then start only MySQL
docker compose down
docker compose up -d db

# Restore a compressed backup
gunzip -c /root/backups/vmdatabase-YYYYMMDD-HHMMSS.sql.gz | \
  docker compose exec -T db \
  sh -c 'exec mysql -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE"'

# Restart the full stack
docker compose up -d
```

## Security Considerations

### 1. Network Security

Caddy is the only public entry point. It publishes ports 80 and 443 and
proxies to the application's Compose-network-only port 5000. Do not publish
the application container directly.

#### Database port

MySQL is published only on `127.0.0.1:3306` for host-local clients. Docker-published
ports bypass `ufw`, so never publish MySQL on `0.0.0.0`; the loopback bind is the
database's host-network boundary.

A loopback port is still reachable by every local user on the host. The shipped
backup script (`scripts/backup-database.sh`) and the maintenance commands in this
guide use `docker compose exec`, not the port. If nothing on the host connects to
`127.0.0.1:3306`, remove the publish with a Compose override, named last in
`COMPOSE_FILE`:

```yaml
# docker-compose.override.yml
services:
  db:
    ports: !reset []
```

The database healthcheck passes the root password to `mysqladmin` through the
`MYSQL_PWD` environment variable, expanded inside the container. Do not change it
back to a `-p<password>` argument: process arguments are visible to every local
user. Use the same form for any command you run by hand, for example
`docker compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -u root'`.

### 2. Access Control

- Change all default passwords immediately
- Use strong, unique passwords for database and admin accounts
- Implement regular password rotation policy
- Review user accounts periodically
- Remove test accounts in production

### 3. File Permissions

```bash
# Verify secure permissions
ls -la .env           # Should be 600 (rw-------)
ls -la templates.yaml # Should be 644 (rw-r--r--)
ls -ld data/          # Should be 755 (rwxr-xr-x)
```

### 4. Database Security

MySQL is reachable only from the host's loopback interface. To remove even that,
add the `ports: !reset []` override from "Database port" above and recreate the
database container:

```bash
docker compose up -d db
```

The override has to be in `COMPOSE_FILE` ("Which Compose files").

### 5. Regular Security Updates

```bash
# Update base images monthly. This replaces containers: first let the portal
# finish and stop it (step 2 of "Redeploy an Existing Production Host").
docker compose pull
docker compose up -d --build

# Update Python dependencies. uv.lock is the authority; requirements.txt is
# generated from it and is what the images install (with --require-hashes).
uv lock --upgrade-package <name>
uv export --frozen --no-dev --no-emit-project -o requirements.txt
# Commit pyproject.toml, uv.lock and requirements.txt together; CI fails if
# they disagree.
```

## Troubleshooting

### Application Won't Start

```bash
# Check container status
docker ps -a

# View detailed logs
docker logs proxmox-vm-automation-prod --tail=200

# Common issues:
# - Database not ready: Wait 30 seconds and check again
# - Port conflict: ports 80 and 443 are Caddy's literal mappings in docker-compose.prod.yml; stop the other listener, or change the mapping in a Compose override
# - Permission issues: Check file permissions
```

### Database Connection Issues

```bash
# Verify database is running
docker exec mysql-db-prod mysqladmin -u root -p ping

# Check connection from app container
docker exec proxmox-vm-automation-prod python -c "
import pymysql
conn = pymysql.connect(host='db', user='vmuser', password='vmpassword', database='vmdatabase')
print('Connection successful')
"

# Reset database connection
docker compose restart vm-automation
```

### Proxmox Connection Issues

```bash
# Test Proxmox API from the container with the app's own client, which uses
# the token when one is set and keeps credentials out of its error messages
docker exec proxmox-vm-automation-prod python -c "
from app.proxmox_service import get_proxmox_connection
print('Proxmox version:', get_proxmox_connection().version.get())
"
```

### High Memory Usage

Do not increase or decrease the Gunicorn worker count as a memory
workaround. Production must run exactly one gevent worker. APScheduler and
the SSE event bus are in-process, so additional workers duplicate the
scheduler and split SSE subscribers.

```bash
docker stats proxmox-vm-automation-prod
docker compose logs --tail=100 vm-automation
docker compose restart vm-automation
```

### Expired VMs Not Being Destroyed

```bash
# Check background task logs
docker logs proxmox-vm-automation-prod 2>&1 | grep -i "expiration\|expired"

# Restart the application container if the expiry loop is not running
docker compose restart vm-automation
```

Do not invoke `check_and_destroy_expired_vms()` from a separate Python
process. Creating another application instance starts a second infinite
expiry loop and another APScheduler. Restart the existing container instead.

## Performance Tuning

### Gunicorn Workers

Production must run exactly one gevent worker, as configured in
`gunicorn.conf.py`. APScheduler and the SSE event bus both keep state in the
worker process. More than one worker runs competing schedulers and splits
SSE delivery across separate subscriber sets. Node-memory admission, VMID
allocation, VM lifecycle locks and the password-reset limiter are shared
through the database and are not a reason for the limit.

### Database Optimization

`docker-compose.prod.yml` currently configures MySQL for UTF-8 and 300
connections:

```yaml
command: --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci --max-connections=300
```

### Container Resource Limits

`docker-compose.prod.yml` does not set CPU or memory limits. It raises the
application container's `nofile` soft and hard limits to 65536 for
classroom-sized SSE fan-out.

## Support and Maintenance

### Routine Maintenance Schedule

**Daily:**
- Monitor container health
- Review error logs

**Weekly:**
- Check disk space usage
- Review VM creation/destruction logs
- Verify backups are running

**Monthly:**
- Update Docker images
- Optimize database tables
- Review and clean old logs
- Test backup restoration
- Review user accounts

**Quarterly:**
- Security audit
- Performance review
- Update documentation
- Review and update dependencies

### Getting Help

If you encounter issues:

1. Check this documentation
2. Review application logs
3. Check Docker container logs
4. Verify environment configuration
5. Test Proxmox API connectivity
6. Review GitHub issues (if using version control)

## Additional Resources

- [DEPLOYMENT.md](DEPLOYMENT.md) - Standard deployment guide
- [DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md) - Development setup
- [AUTHENTICATION.md](AUTHENTICATION.md) - Authentication system
- [RELEASING.md](RELEASING.md) and [DEPLOY-FROM-RELEASE.md](DEPLOY-FROM-RELEASE.md) - Release images
- [DOCKER.md](DOCKER.md) - Docker configuration details
- [CLOUD_BACKENDS.md](CLOUD_BACKENDS.md) - AWS and Google Cloud backends: setup, Headscale policy, VLAN isolation, teardown

---

These docs describe `main`; the release notes in `CHANGELOG.md` say which release contains what.
