# Docker deployment

## Quick Start with Docker

### Prerequisites
- Docker and Docker Compose installed
- `.env` file configured with Proxmox credentials, or with the cloud settings
  of every backend in `ENABLED_BACKENDS` (`.env.example`, `docs/CLOUD_BACKENDS.md`)
- `templates.yaml` configured with your templates

### Running with Docker

```bash
# Start the application (development stack)
docker compose up -d --build

# View logs
docker compose logs -f vm-automation

# Stop the application
docker compose down
```

The development stack publishes the app on `http://127.0.0.1:5001`
(container port 5000). The production stack, `docker-compose.prod.yml`,
publishes no app port: Caddy serves it on 80 and 443 and proxies to
`vm-automation:5000`. Which compose file does what is in the README's
"Project Structure"; the production procedure is
[PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md).

Images: `Dockerfile` (development, runs `scripts/init_db.py` then `run.py`) and
`Dockerfile.prod` (Gunicorn with one gevent worker, non-root `appuser`, a
`/auth/health` health check). A released image is
`ghcr.io/ragnar-security/lab-playground:X.Y.Z` ([DEPLOY-FROM-RELEASE.md](DEPLOY-FROM-RELEASE.md)).

### Database

The compose stack runs MySQL 8. Its data persists in the `db_data` Docker
volume; `docker compose down -v` deletes it.

### Files the containers use

```
├── Dockerfile            # Development image
├── Dockerfile.prod       # Production image
├── docker-compose*.yml   # dev, prod, release, droplet, hub, test, local-example
├── templates.yaml        # Your lab catalog (untracked), mounted read-only
├── .env                  # Your settings (untracked)
├── data/                 # Bind-mounted at /app/data: the untracked roster CSV,
│                         #   failed_vms.log, the untracked-survivors file
├── app/  templates/  static/  scripts/   # copied into the image
└── requirements.txt      # Hash-pinned, generated from uv.lock
```

## Database API

### List VMs

Login required. A student sees their own VMs and those of their groups (never
KOTH-game VMs); an admin sees all. A student whose lab may run in several places
reads `null` for `node`, `backend` and the other fields that would tell where it
runs. The pages use `GET /api/labs` and `GET /api/jobs` instead (README, "API
Reference").

```
GET /api/vms
GET /api/vms?active=true  (only active/not destroyed)
GET /api/vms?active=false (all VMs including destroyed)
```

Response:
```json
{
  "success": true,
  "count": 5,
  "vms": [
    {
      "id": 1,
      "vmid": 100,
      "vm_name": "student-alice",
      "vm_type": "qemu",
      "node": "node1",
      "backend": "proxmox",
      "provider_id": null,
      "deployment_id": null,
      "network_slot": null,
      "template_name": "Example Lab/linux-workstation",
      "student_name": "alice",
      "memory": 2048,
      "cores": 1,
      "storage": 32,
      "ip_address": "192.0.2.100",
      "created_at": "2026-01-27T10:30:45.123456",
      "expires_at": "2026-01-27T22:30:45.123456",
      "is_entry_point": true,
      "owner_group_id": null,
      "destroyed": false,
      "deletion_retry_count": 0,
      "deletion_last_attempt_at": null,
      "deletion_alert_sent": false,
      "destroyed_at": null
    }
  ]
}
```

### Get specific VM details
```
GET /api/vms/<vmid>
```

Somebody else's machine answers 404, the same as a number that does not exist.

## Database Schema

The `vm_records` table tracks all created VMs:

| Column | Type | Description |
|--------|------|-------------|
| id | Integer | Primary key |
| vmid | Integer | Portal VM ID (unique); the Proxmox VMID. Cloud machines carry it in a tag (AWS) or label (GCP), and GCP also uses it in the instance name (`lp-<site-id>-<vmid>`) |
| vm_name | String | VM hostname |
| vm_type | String | 'lxc' or 'qemu'; 'aws' or 'gcp' for a cloud machine |
| node | String | Proxmox node name; the availability zone or zone for a cloud machine |
| backend | String | 'proxmox', 'aws' or 'gcp'; rows from before the column existed are 'proxmox' |
| provider_id | String | Cloud instance identifier; NULL for Proxmox |
| deployment_id | String | Groups the machines of one launch |
| network_slot | Integer | The network slot (VLAN tag) the VM was placed in |
| template_name | String | Template display name |
| student_name | String | Student identifier |
| memory | Integer | RAM in MB |
| cores | Integer | CPU cores |
| storage | Integer | Storage in GB |
| created_by_user_id | Integer | Owner (foreign key to `users.id`) |
| is_entry_point | Boolean | The entry-point machine of its deployment |
| owner_group_id | Integer | Owning student group for a group lab; NULL for an individual lab |
| koth_game_id | Integer | The KOTH game the VM belongs to; NULL otherwise |
| ip_address | String | Assigned IP address |
| created_at | DateTime | VM creation time |
| expires_at | DateTime | Scheduled expiration |
| destroyed | Boolean | Whether VM has been destroyed |
| destroyed_at | DateTime | Destruction timestamp |
| deletion_retry_count, deletion_last_attempt_at, deletion_alert_sent | Integer, DateTime, Boolean | Retry state of a failed deletion |
| networks | String | `entry,internal`, `entry` or `internal`; NULL when not recorded (launched before it was) |
| address_hidden | Boolean | Only staff see the whole address (`mask_ip` at launch); NULL means no |
| catalog_name | String | What the catalog called the machine at launch |

The other tables the jobs use are `lab_jobs` (one launch or destroy) and
`lab_job_steps` (its steps). `lab_terminals` and `lab_terminal_lines` hold the text
that people read about each lab, `lab_terminal_hides` who has hidden it.
`launch_claims` holds launches whose outcome is not settled.

## Environment Variables

Create `.env` from `.env.example`, which lists every setting. The Proxmox ones:
```
PROXMOX_HOST=<proxmox-host>
PROXMOX_USER=root@pam
PROXMOX_TOKEN_ID=your-token-id
PROXMOX_TOKEN_SECRET=your-token-secret
```

They are required only while `proxmox` is in `ENABLED_BACKENDS` (default
`proxmox`). Enabling `aws` or `gcp` requires `LAB_SITE_ID` and that cloud's
`AWS_*` / `GCP_*` settings instead; cloud credentials never go in a tracked
file (`docs/CLOUD_BACKENDS.md`, "Configure and validate the portal").

## Volume Mounts

- `/app/data` - Runtime files: the roster CSV, `failed_vms.log`, the untracked-survivors file. The database lives in the `db_data` volume, not here.
- `/app/.env` - Environment configuration, read-only (development stack only; the production stack passes settings through `environment:`)
- `/app/templates.yaml` - Template configuration (read-only)
