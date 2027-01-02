# Deploying from a release bundle

This bundle runs one released version of Ragnar Lab Playground from its
published image, `ghcr.io/ragnar-security/lab-playground:<version>`, without a
git checkout. It holds the production Compose stack, the release override, the
Caddy configuration, example configuration files, the database backup script,
every migration script, and `CHANGELOG.md`. It holds no site configuration:
you create `.env` and `templates.yaml` yourself, and the bundle never
overwrites them.

The full production guide, including TLS, Proxmox credentials and post-deploy
checks, is `docs/PRODUCTION_DEPLOYMENT.md` in the repository.

Requirements: Docker with the Compose v2 plugin, version 2.24.0 or later
(`docker compose version`), and a DNS name for the site pointing at the host.

## 1. Verify what you downloaded

Download `lab-playground-<version>-deploy.tar.gz` and `SHA256SUMS` from the
GitHub Release, then check that the release workflow built both from the
release tag. `-R` alone would accept an attestation from any workflow on any
branch of the repository; `--signer-workflow` and `--source-ref` close that.
The release notes repeat these commands with the tag's commit filled in as
`--source-digest`.

```bash
sha256sum -c SHA256SUMS
gh attestation verify lab-playground-<version>-deploy.tar.gz \
  -R Ragnar-Security/Ragnar-Lab-Playground \
  --signer-workflow Ragnar-Security/Ragnar-Lab-Playground/.github/workflows/release.yml \
  --source-ref refs/tags/v<version>
gh attestation verify oci://ghcr.io/ragnar-security/lab-playground:<version> \
  -R Ragnar-Security/Ragnar-Lab-Playground \
  --signer-workflow Ragnar-Security/Ragnar-Lab-Playground/.github/workflows/release.yml \
  --source-ref refs/tags/v<version>
```

## 2. Unpack and configure

Pick a directory and keep its name: Compose names the database volume after
it, so a renamed directory starts with an empty database unless `.env` sets
`COMPOSE_PROJECT_NAME`.

```bash
tar -xzf lab-playground-<version>-deploy.tar.gz
mv lab-playground-<version> /opt/lab-playground
cd /opt/lab-playground
cp .env.example .env && chmod 600 .env
cp templates.example.yaml templates.yaml && chmod 644 templates.yaml
mkdir -p data backups
```

Edit `.env` for your site, and add these two lines so that a plain
`docker compose` uses the release image:

```bash
COMPOSE_FILE=docker-compose.prod.yml:docker-compose.release.yml
LAB_PLAYGROUND_VERSION=<version>
```

`LAB_PLAYGROUND_VERSION` may also pin the image digest from the release notes,
for example `1.0.0@sha256:<digest>`. It must name an exact release: the
preflight below refuses a moving tag such as `latest`, which would let any
restart change what runs. Edit `templates.yaml` for your Proxmox
cluster.

To place labs on AWS or Google Cloud as well, or instead, set
`ENABLED_BACKENDS`, `LAB_SITE_ID` and the enabled cloud's `AWS_*` / `GCP_*`
settings from the cloud section of `.env.example`, and add the backend blocks
shown by `templates.example.yaml`'s `multi-backend-example` group. The cloud
base infrastructure must exist first. The runbook, `docs/CLOUD_BACKENDS.md` in
the repository (not in this bundle), covers it and the credentials. A host
without an instance role or metadata-server identity needs its own
`docker-compose.cloud.yml` override, named last:
`COMPOSE_FILE=docker-compose.prod.yml:docker-compose.release.yml:docker-compose.cloud.yml`.
Keep `.env.example`'s `ENABLED_BACKENDS=proxmox` for a Proxmox-only portal.

For Proxmox, prefer an API token to a password: a token can be limited to what
the portal needs and revoked on its own. Set `PROXMOX_USER` to the token's owner
(`user@realm`), `PROXMOX_TOKEN_ID` to the token name only (the part after `!`),
`PROXMOX_TOKEN_SECRET` to the UUID Proxmox showed when it created the token, and
leave `PROXMOX_PASSWORD` empty. Set both token settings or neither; a copied
line break or space in the secret is refused at startup. The user needs
`Sys.Audit` on every node that runs labs and `VM.Audit` on the VMIDs of the
labs, among others (`docs/PRODUCTION_DEPLOYMENT.md`). Leave
`SEED_TEST_STUDENT` unset: production refuses it, because the account it seeds
has a published password.

Then check `.env` against the production rules:

```bash
python3 scripts/preflight_env.py .env
```

The preflight names each problem without printing its value, and warns when
`.env` is readable or writable by other users (fix it with `chmod 600 .env`).

MySQL is published on `127.0.0.1:3306` for host-local clients. The bundled
backup script uses `docker compose exec` instead, so if nothing on the host
connects to that port, remove it with this `docker-compose.override.yml`, added
last to `COMPOSE_FILE`:

```yaml
services:
  db:
    ports: !reset []
```

## 3. Start

```bash
docker compose pull
docker compose up -d
docker compose ps                                  # all three healthy
curl -s https://lab.example.edu/auth/health        # "version": "<version>"
```

## 4. Back up

`scripts/backup-database.sh` writes a gzipped MySQL dump to `/root/backups`.
To run it nightly, install the units in `scripts/systemd/` and set
`COMPOSE_DIR=/opt/lab-playground` in `/etc/default/vm-automation-backup`
(see `vm-automation-backup.env.example`).

## Term changeover

The roster changeover (`scripts/term_changeover.sh`) and the Headscale policy
scripts are not in this bundle. Run them on an operator machine from a git
checkout of the same release tag as this portal, as
`docs/TERM_CHANGEOVER.md` in the repository describes; that checkout's
`scripts/site.env` points at this host. Upgrade Headscale to 0.29.8 or a later
0.29.x before running a changeover or key rotation.

## Upgrading to a later release

1. Read every `### Upgrade notes` section in the new `CHANGELOG.md` between
   your version and the new one.
2. Back up: `scripts/backup-database.sh`. Your current version is the
   rollback target.
3. Drain and stop the portal, steps 1 to 3 of "Before every change of the image"
   below, while `.env` still names your current version.
4. Unpack the new bundle over the directory. It replaces only the files it
   ships; `.env`, `templates.yaml`, `data/` and `backups/` are untouched:
   `tar -xzf lab-playground-<new>-deploy.tar.gz --strip-components=1 -C /opt/lab-playground`.
5. Set `LAB_PLAYGROUND_VERSION` in `.env` to the new version, then pull it:
   `docker compose pull vm-automation`. Run the migrations and commands the
   upgrade notes list, in their order, from the new image, before it starts
   serving. Stop at the first one that fails:

   ```bash
   docker compose run --rm -T vm-automation python scripts/<migration>.py
   ```

   For example, the release that adds multi-machine labs lists
   `migrate_add_vm_lab_network.py`, the release that adds `deploy_order` lists
   `migrate_add_deploy_order.py`, and the release with launch and destroy jobs
   lists `migrate_add_lab_jobs.py`: the new code reads the columns they add,
   and `scripts/init_db.py` names each one at startup while its columns are
   missing.

6. When crossing the release that adds multi-machine labs, use the jumpbox
   and policy tools from the release tag in the repository. The deploy
   bundle does not include the full toolset. Before applying the updated
   jumpbox, set `LAB_FIXED_HOSTS` in `scripts/site.env` if using fixed
   addresses or lab DNS (for example `10-29`) and dry-run first. If the dry
   run lists leases to retire or an internal `JUMPBOX_DHCP_RESERVATIONS`
   entry uses a host in the range, follow "Moving from a `static_mac`
   reservation" in `docs/MULTI_MACHINE_LABS.md` at the release tag: destroy
   the affected labs before applying.

   Run `jumpbox_configure.sh --apply` on every jumpbox to install VLAN-scoped
   DHCP ranges. The apply tests the complete candidate dnsmasq configuration
   before writing and restores the files and leases if dnsmasq does not
   return under a new PID. If enabling fixed addresses, set the same value
   in the portal's `.env` **after** applying the jumpbox. With the three
   audit variables exported for a separate read-only token (`Sys.Audit`
   on `/`, `VM.Audit` on `/vms`), dry-run activation against the printed
   fingerprint, then repeat with `--apply`. Do not widen the portal token.

   ```bash
   docker compose run --rm -e PROXMOX_AUDIT_USER -e PROXMOX_AUDIT_TOKEN_ID \
     -e PROXMOX_AUDIT_TOKEN_SECRET vm-automation \
     python scripts/accept_lab_network.py '<sha256>'
   ```

7. `docker compose up -d`, then check `/auth/health` reports the new
   version. Before adding labs that use TCP readiness, add the portal's
   tailnet IP to `JUMPBOX_TAILNET_STAFF_IPS` in `scripts/site.env`. Run
   `scripts/apply_headscale_policy.sh --apply` to install the staff IP on
   the jumpbox and apply and verify the Headscale policy. Confirm a
   connection from inside the portal container to a test guest's internal
   listening port, and confirm guests cannot reach the portal's tailnet
   TCP ports. See `docs/MULTI_MACHINE_LABS.md` in the repository at the
   release tag for the complete procedure.

## Before every change of the image

Also when going back to an older one. Do it in this order:

1. While the portal serves:
   `docker compose exec vm-automation python scripts/list_unsettled.py`.
   Status 0: go on. Status 1: something is listed; leave the portal running until
   it has settled that. Status 2: the database could not be read, so nothing is
   known. Neither 1 nor 2 allows the change.
2. `docker compose stop vm-automation`
3. The same check on the **same** image, so before `LAB_PLAYGROUND_VERSION`
   changes: `docker compose run --rm -T vm-automation python scripts/list_unsettled.py`.
   Not 0: `docker compose start vm-automation`, wait, and begin again at 1.
4. Change the version, then `docker compose up -d`.

It lists launches and destroys that run or are not confirmed, machines that may
have been started without a record, and King of the Hill games that are being
deployed. A game left so by a restart needs "Force reset" on its page.

**From a release without `scripts/list_unsettled.py`** (2.3.x and before):

1. `docker compose stop caddy`: the portal takes no new requests, and those under
   way go on. With a proxy of your own, block every request that changes
   something there instead.
2. Run this until every count is 0, and then wait two more minutes for destroys
   that are under way:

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
   above 0: `docker compose start vm-automation`, wait, and go back to 2.
4. Change the version, then `docker compose up -d`, which starts the proxy again.

### Rollback

Before rolling back to a version without jobs (any release before the one that
adds `lab_jobs`), follow "Before every change of the image" above. The older
version does not continue a destroy that was cut short, and it cannot settle a
launch whose outcome is unknown. Keep the database: it ignores the added tables
and columns. An emergency rollback without the drain leaves a destroy that the
newer release finishes when it returns, and machines of a running launch that the
older release neither shows nor removes before their end time. "Rollback" under
the release's upgrade notes in `CHANGELOG.md` has the details.

Before rolling back to a version without multi-machine labs:

1. **Disable:** remove every group using `address`, `dns`, `start_after`
   or `ready` from the catalog on the running new image. Setting
   `enabled: false` is not enough to prevent direct launch on an older image.
2. **Drain and fence:** block new launch requests at the ingress, including
   admin launches, without interrupting in-flight requests. Wait for those
   deploys to finish, for both database counts below to be zero, and for the
   portal to import both pending survivor files (step 4), so that neither
   exists: the older release would import them without their fixed addresses.
   Then stop the portal (`docker compose stop vm-automation`) and check both
   files once more.

   ```sql
   SELECT COUNT(*) FROM vmid_reservations;
   SELECT COUNT(*) FROM node_memory_reservations;
   ```

3. **Switch:** record the counts and check the files in step 4. Then set
   `LAB_PLAYGROUND_VERSION` to the previous image pinned by tag and digest
   (see section 2) and run `docker compose up -d`.
4. **Keep:** retain the database and `data/`, including the additive schema
   and activation row. Leave the jumpbox on the new scripts; an older
   `jumpbox_configure.sh --apply` reinstates untagged DHCP ranges. Keep the
   lab-hosts file if the count below is nonzero or if
   `grep -c '"lab_address"' <file>` finds entries in either pending survivor
   file (`data/untracked-survivors.jsonl` or `data/untracked-survivors.jsonl.importing`).
   An unreadable file is not a zero count.

   ```sql
   SELECT COUNT(*) FROM vm_records
   WHERE destroyed = 0 AND (lab_address IS NOT NULL OR start_wave IS NOT NULL);
   ```

Before rolling back to a version without `deploy_order`, whether or not you
used it, run this query on the newer version. It must return **no row**:

```sql
SELECT 'replaced lab' AS blocks_rollback, vmid, vm_name, student_name, backend
FROM vm_records WHERE destroyed = 0 AND replaced_at IS NOT NULL
UNION ALL
SELECT 'unsettled launch', vmid, template_name, student_name, backend
FROM launch_claims;
```

Otherwise the older version can keep a replaced lab running, or lose sight of a
machine. "Turn it off or roll back" in `docs/CLOUD_BACKENDS.md` in the
repository says how to drain them.

For other rollbacks, set `LAB_PLAYGROUND_VERSION` to the previous version
and run `docker compose up -d`. Restore the database backup only when the
upgrade notes say the migrations cannot be undone by a code rollback alone.

**A rollback from 2.0.0 to 1.1.0 needs more than the version:** follow
`docs/INTERNAL_VLAN_ROLLOUT.md`, section 8, item 5, in the repository. It
drains the staff-only (`admin_only`) labs and switches to a catalog without
`admin_only` groups first, keeps the database (no restore) and `data/`, and
restores `JUMPBOX_VLAN_BANDS` in `.env` and in the operator checkout's
`scripts/site.env`.

If the rollback target also predates cloud support, check the cloud state
**before switching**. A version without cloud backends (v1.0.0) ignores the
backend columns but never destroys a cloud machine, and sets a cloud line
in the failed-deploy survivor files aside as corrupt. A cloud guest left
by a failed deploy during a database
outage can exist only in those files, with no record. Roll back to such a
version only when **both** hold: no live cloud record, and no cloud line in
`data/untracked-survivors.jsonl` or `.importing`. Run the two checks in step
7, "Roll back", of "Redeploy an Existing Production Host" in
`docs/PRODUCTION_DEPLOYMENT.md` in the repository. Until both are clean, tear
the clouds down (`docs/CLOUD_BACKENDS.md`, "Teardown and incident response")
and let the current release import and destroy the survivors.
