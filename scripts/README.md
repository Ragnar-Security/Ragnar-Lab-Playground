# Scripts

Utility scripts for database management, deployment, and system administration.

## Database Scripts

- **init_db.py** - Initialize the database schema
  ```bash
  python scripts/init_db.py
  ```

- **migrate_db.py** - Oldest schema changes; every later change has its own idempotent `migrate_<topic>.py` (see `docs/PRODUCTION_DEPLOYMENT.md`, step 3 of "Redeploy an Existing Production Host")
  ```bash
  python scripts/migrate_db.py
  ```

- **cleanup_db.py** - Clean up old database entries
  ```bash
  python scripts/cleanup_db.py
  ```

- **import_students.py** - Import students from CSV file
  ```bash
  python scripts/import_students.py data/students.csv
  ```

## Shell Scripts

- **backup-database.sh** - Backup the MySQL database
  ```bash
  bash scripts/backup-database.sh
  ```

- **deploy_auth.sh** - Deploy authentication system updates
  ```bash
  bash scripts/deploy_auth.sh
  ```

- **fix_database.sh** - Fix common database issues
  ```bash
  bash scripts/fix_database.sh
  ```

- **rotate_headscale_keys.sh** - Rotate students' Headscale pre-auth keys
  (dry run unless `--apply`; see `docs/TERM_CHANGEOVER.md`)
  ```bash
  bash scripts/rotate_headscale_keys.sh --only <login>
  ```

- **update_headscale_keys.py** - Store `login,key` rows from stdin in the
  portal database; run by the rotation script inside the app container

- **Image builder** - moved to its own public repo,
  [`Ragnar-Security/lab-image-builder`](https://github.com/Ragnar-Security/lab-image-builder),
  which keeps a copy of `sync_template.sh` for its Proxmox backend

## VLAN layout, Headscale and jumpbox tools

- **accept_vlan_layout.py** - Record a changed `VLAN_BANDS` (dry run by default; `docs/INTERNAL_VLAN_ROLLOUT.md`, section 2)
- **audit_vlan_pairs.py** - Check exported VLAN pairs: `docker exec <PORTAL_APP_CONTAINER> python scripts/export_network_slots.py | python3 scripts/audit_vlan_pairs.py -` must print `ok`; before an upgrade from a portal without `VLAN_BANDS`, add `--bands '<new VLAN_BANDS value>'`
- **migrate_add_vlan_layout_record.py**, **migrate_add_protected_vlans.py** - Tables for the recorded layout and the protected VLANs
- **apply_headscale_policy.sh**, **headscale_policy.py**, **record_protected_vlans.py** - Render and apply the per-student policy, then record the protected VLANs
- **term_changeover.sh**, **headscale_term_changeover.sh** - Roster changeover (`docs/TERM_CHANGEOVER.md`)
- **jumpbox_provision.sh**, **jumpbox_configure.sh**, **jumpbox_netgen.py**, **jumpbox_accounts.sh** - The lab router (`docs/JUMPBOX.md`)
- **preflight_env.py** - Check `.env` against the production rules
- **sync_template.sh** - Replicate a Proxmox template to another node

## Usage

All scripts should be run from the project root directory:

```bash
cd /path/to/automation
python scripts/<script_name>.py
# or
bash scripts/<script_name>.sh
```
