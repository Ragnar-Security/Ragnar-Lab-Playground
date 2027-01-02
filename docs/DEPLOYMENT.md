# General deployment guide

This guide covers the development stack (`docker-compose.yml`) and the checks
that apply to any deployment. For production, use
[PRODUCTION_QUICK_START.md](PRODUCTION_QUICK_START.md) and
[PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md); to run a published
release image, use [DEPLOY-FROM-RELEASE.md](DEPLOY-FROM-RELEASE.md).

## First-time deployment (development stack)

> **Shared Proxmox cluster?** A fresh portal's orphan reaper is on by default, reads every guest in the
> cluster and deletes app-named guests past their `Expires:` line that have no record in *its own*
> database, which includes guests another portal still tracks. Do not point a new database at a
> cluster other people use with these steps; follow
> [LOCAL_TEST_INSTANCE.md](LOCAL_TEST_INSTANCE.md) (reaper off first, test logins, test network).

```bash
# 1. Clone the repository
git clone git@github.com:Ragnar-Security/Ragnar-Lab-Playground.git
cd Ragnar-Lab-Playground

# 2. Create operator-owned configuration
cp .env.example .env
cp templates.example.yaml templates.yaml
# Edit both: Proxmox credentials, SECRET_KEY, ADMIN_PASSWORD, your template VMIDs

# 3. Start the stack
docker compose up -d --build

# 4. Watch the first start; the app retries until MySQL is ready
docker compose logs -f vm-automation

# 5. Check it is up (the dev stack publishes 127.0.0.1:5001)
curl http://localhost:5001/auth/health
```

At every container start, `scripts/init_db.py` runs before the app
(`Dockerfile`): it creates missing tables, verifies the schema, seeds the
admin account (`ADMIN_LOGIN_ID`, `ADMIN_PASSWORD`; skipped with
`SEED_ADMIN_ACCOUNT=false`), and imports the whitelist from
`data/students_merged.csv` only while the whitelist table is entirely empty (any row, including the integration test student's, makes it skip; load a roster then with `scripts/import_students.py` or `scripts/term_changeover.sh`). It
seeds the integration test student only when `SEED_TEST_STUDENT=1`; leave
that unset everywhere except `docker-compose.test.yml`, because the account
has a known password.

The dev stack's containers are `proxmox-vm-automation` (the app) and
`mysql-db`; the database is `vmdatabase` for user `vmuser`, with the
development-only credentials written in `docker-compose.yml`. The production
stack uses `proxmox-vm-automation-prod` and `mysql-db-prod`, with credentials
from `.env`.

## Upgrading an existing database

`db.create_all()` creates missing tables but never adds a column to an
existing one, so every release that changes the schema ships an idempotent
migration under `scripts/migrate_*.py`. Back up first, then run the ones the
release needs, before the new code starts. The list for each release is under
its `### Upgrade notes` in [CHANGELOG.md](../CHANGELOG.md), and the production
procedure, with the full list and the order, is step 3 of "Redeploy an Existing
Production Host" in [PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md).

```bash
# Backup (production: scripts/backup-database.sh)
docker compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysqldump -u"$MYSQL_USER" --single-transaction --no-tablespaces "$MYSQL_DATABASE"' > backup.sql

# Stop the app, keep MySQL up, and build (or pull) the target image
docker compose stop vm-automation
docker compose up -d db
docker compose build vm-automation

# Run each migration in a one-off container of the NEW image. The command is
# overridden, so init_db.py and the server do not start (init_db can refuse to
# boot before a layout migration has run)
docker compose run --rm --no-deps vm-automation python scripts/migrate_<topic>.py

docker compose up -d
```

If a migration has not run, `init_db.py` does not start the portal. Its message
begins "The portal was not started, because the database is from an earlier
version" and names what is missing and the migrations to run, in order. On a
throwaway development database, `docker compose down -v` drops the volume and
starts clean; it deletes all data.

## Verification

```bash
# Containers and logs
docker compose ps
docker compose logs vm-automation --tail 50

# Health: reports the running version
curl http://localhost:5001/auth/health

# Log in as the admin (a session cookie is returned)
curl -i -X POST http://localhost:5001/auth/login \
  -F "login_id=<ADMIN_LOGIN_ID>" -F "password=<ADMIN_PASSWORD>"
```

## Common issues

- **`Database not ready, retrying`**: MySQL is still starting; the app keeps
  retrying for up to 30 seconds (30 tries, one second apart).
- **A configuration error instead of a retry**: an invalid `.env` value, a
  missing or invalid `templates.yaml`, or a rejected admin password stops
  startup at once with the reason in the log. Fix it and recreate the
  container.
- **`No module named 'app'`**: the image is broken; rebuild with
  `docker compose build --no-cache`.
- **Admin login fails**: check `ADMIN_LOGIN_ID` and `ADMIN_PASSWORD` in
  `.env`. The seed never changes an account that already exists. To reset a
  password, use an admin-issued reset link from another admin (README, "Password recovery"). If the seeded account is the only admin, no link can be issued: set the password from the operator console (`docs/AUTHENTICATION.md`, "Reset User Password").

## After deploying

1. Import the roster: `docker compose exec vm-automation python scripts/import_students.py <csv>`
   (the CSV must be readable inside the container, for example under
   `data/`). Between terms use `scripts/term_changeover.sh`
   ([TERM_CHANGEOVER.md](TERM_CHANGEOVER.md)).
2. Install database backups with `scripts/backup-database.sh` and the units
   under `scripts/systemd/`.
3. Open the firewall for the selected deployment (production serves 80 and
   443 through Caddy) and keep MySQL on loopback.
4. On a Proxmox site, build the lab network: [JUMPBOX.md](JUMPBOX.md), then
   the per-student policy ([CLOUD_BACKENDS.md](CLOUD_BACKENDS.md), "Apply the
   Headscale policy").

## Rollback

Stop the new stack, restore the database backup into a fresh MySQL, then start
the previous release. Production's procedure is "Recovery Procedure" in
[PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md) and the rollback notes in
[DEPLOY-FROM-RELEASE.md](DEPLOY-FROM-RELEASE.md); a code rollback alone is not
enough when a release's upgrade notes say its migrations cannot be undone.
