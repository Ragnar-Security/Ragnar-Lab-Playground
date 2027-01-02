# Ragnar Lab Playground

A reusable Flask lab portal for deploying, managing, and destroying lab virtual machines on Proxmox and, optionally, Amazon EC2 and Google Compute Engine. Students use a website while operators control access, lab visibility, and the VM fleet.

Each deployment group runs on one backend, chosen in `templates.yaml` by `backend:` on the group (default `proxmox`) or on a machine. `ENABLED_BACKENDS` lists the backends a portal may use; unset, it is `proxmox` alone and the portal behaves as v1.0.0 did. **`proxmox`, `aws` and `gcp` are the only backends** (`KNOWN_BACKENDS` in `app/backends/base.py`): startup refuses any other name in `ENABLED_BACKENDS`, Azure included, and a group that names one is refused as an unknown backend. Cloud labs need base infrastructure the operator creates once (VPC, subnet router, IAM); [docs/CLOUD_BACKENDS.md](docs/CLOUD_BACKENDS.md) is the runbook for that, the settings, cost, and teardown.

**Which version does this describe?** This README, and every file under `docs/`, describe `main`. The latest tagged release can be behind it: [CHANGELOG.md](CHANGELOG.md) lists what `main` adds under `## [Unreleased]`, and each release's section says what that release contains and how to upgrade to it. To run a release, follow "Install from a release" below and the docs bundled in that release's deploy bundle.

## Features

### For Students
- **Numbered pages** for launch, my labs, VPN and King of the Hill, on a computer, a phone and with the keyboard (`docs/STUDENT_GUIDE.md`)
- **One-click launch** -- choose a lab and press Launch; the portal provisions all VMs in parallel with automatic retries and shows every real step, which goes on when the page is closed, on another device and after a restart of the portal
- **Lifecycle management** -- extend a lab when less than 60 minutes remain, or destroy it when finished
- **Network path and first command** -- each lab shows how its machines are reached, and a command per machine ready to copy, from the catalog's `connect` and `start_here`; Remote Desktop labs offer an `.rdp` file and instructions
- **Group labs** -- a `group_mode: true` lab is deployed once per student group, on the group's own VLAN pair; any member can deploy it, and any member can destroy it. Students who are in no group do not see group labs, and an enabled group lab can still be hidden by lab assignments (see "Student groups and group labs")
- **VPN instructions that match the site** -- the vpn page shows Tailscale/Headscale setup and the student's key under `VPN_MODE=headscale`, a site-written connection guide under `external`, and there is no such page under `none`

### For Admins
- **Staff pages** -- machines, people, groups, access and settings: bulk extend and destroy, launches that are not settled, accounts, lab catalog problems and alert testing
- **Lab assignment restrictions** -- control which deployment groups each student can see (unrestricted by default; restrict by assigning specific students)
- **Student management** -- enable/disable accounts, toggle admin role, view per-student VM counts, issue one-time password reset links
- **Student groups** -- create groups and set their members on the groups page, or preview and apply a YAML file (`examples/groups.yaml`); each group gets its own entry and internal VLAN
- **Bulk operations** -- extend or destroy many VMs at once; a bulk destroy runs as a job
- **CSV import** -- import student whitelist from Canvas CSV exports; VLAN tags and Headscale keys are pre-assigned
- **Alert system** -- email, webhook (Slack/Discord), database, and file alerts for failed VM deletions and config corruption

### King of the Hill (KOTH) Mode
- **Competitive lab arena** -- one shared deployment of a `templates.yaml` group, multiple `StudentGroup`s play as teams, single-active-game enforced at the DB. Proxmox backend only: a `koth_mode` group on a cloud backend is refused, and on Proxmox a game starts only after `scripts/apply_headscale_policy.sh --apply` has recorded its internal VLAN as protected (below)
- **Live scoreboard + network map** -- the networks from the outside to the inside with the team that holds each host, scoreboard with rank/score, event log, all updated via Server-Sent Events
- **Token-authenticated box claims** -- the server pulls ownership every tick; the game's `claim_mode` picks how: `beacon` (a team serves its submission token on a TCP port of a rooted box; the claim read itself makes no Proxmox API call), `file` (the team writes it to the claim file, `/koth/claim` by default, read through the guest agent; a Windows template sets `koth_claim_file`, for example `C:\koth\claim`) or `both` (the default for new games; the beacon wins a conflict); per-team submission tokens are rotatable
- **Service-uptime scoring** -- in-process port scanner ticks every 12s, awards points for each open service the team owns; exponential late-game multiplier
- **Admin-defined flags** -- per-game flags entered in the admin UI, submitted on the KOTH page (`/koth/api/flags/submit`, session-authenticated), deduplicated per (flag, team)
- **Pause + hide controls** -- pause non-admin deployments while the game is in progress; hide scoreboard or map for end-of-game reveal
- **Deploy / redeploy** -- redeploy preserves scores/teams/history but re-clones VMs (new IPs, ownership clears)
- See [docs/KING_OF_THE_HILL.md](docs/KING_OF_THE_HILL.md) for the full guide. Operators enable KOTH on deployment groups in their own `templates.yaml`.

### Infrastructure
- **Proxmox, AWS or Google Cloud per deployment group** -- every lifecycle path dispatches through the VM record's backend. Cloud labs launch without a public address or internet route into the owner's private `/26` slot subnets, reached over the VPN (or the site's own routed network) through one optional subnet router per cloud that the portal starts on demand and stops when idle. `AWS_MAX_VMS` / `GCP_MAX_VMS` cap what can bill at once
- **[Multi-machine labs](docs/MULTI_MACHINE_LABS.md)** -- Proxmox QEMU labs can use fixed internal addresses, a lab DNS server, and ordered starts with guest-agent or TCP readiness checks
- **Weighted load balancing** -- distributes VMs across Proxmox nodes by CPU (30%), memory (30%), and free memory (40%); cloud backends admit against their machine cap instead
- **Cross-node template sync** -- `sync_template.sh` replicates templates between nodes using vzdump/qmrestore (no NFS)
- **Automatic cleanup** -- a background task destroys expired VMs every minute on every backend; a record whose guest was deleted by hand in Proxmox is retired, with an admin alert, once fresh inventory has confirmed the absence for five minutes; a time-boxed orphan reaper removes expired guests that have no record, and on each enabled cloud only leftovers carrying this portal's `LAB_SITE_ID`
- **Per-student VLAN isolation** -- an entry VLAN and an internal VLAN per student (100-199 and 200-299 by default); `VLAN_BANDS` is the one setting that defines every VLAN pool, the jumpbox's subnets and the Headscale policy, and the portal records the layout it numbered students under and refuses to start on a different one until `scripts/accept_vlan_layout.py` accepts it. On a cloud backend the same tags select the student's two network slots
- **Group and KOTH internal networks need a pivot (Proxmox)** -- the Headscale policy grants a group or KOTH game its entry network only, and the jumpbox drops tailnet traffic to and from its internal VLAN; players reach it through a host they hold on the entry network. Not yet enforced on the cloud backends or through another VPN (`docs/INTERNAL_VLAN_ROLLOUT.md`, section 9)
- **Per-student Headscale policy and lab jumpbox** -- `scripts/apply_headscale_policy.sh` renders what each roster login may reach; `docs/JUMPBOX.md` builds the router that serves the Proxmox lab VLANs; `docs/STAGING.md` is the permanent staging stack that proves both before a release reaches students
- **Startup config validation** -- startup refuses an invalid `.env` setting (`validate_config()` in `app/config.py`, mirrored for the Docker host by `scripts/preflight_env.py`) and a missing, unreadable or non-mapping `templates.yaml`; a group that breaks the backend rules is refused at create and reported to admins in the template listing (`config_errors`), before any VM is created

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Backend | Flask 3.1, Python 3.12, APScheduler (in-process scoring and expiry) |
| Database | MySQL 8.0 via SQLAlchemy 2, SQLite for tests |
| Proxmox API | Proxmoxer 2.0 |
| Cloud APIs | boto3 (AWS EC2), google-auth with the Compute Engine REST API (GCP) |
| Frontend | Server templates (Jinja), plain CSS and ES modules, no build step and no third-party requests (`docs/FRONTEND.md`) |
| Fonts | IBM Plex Sans (sentences), JetBrains Mono (navigation, names, commands), served by the portal |
| Configuration | `.env` + `templates.yaml` |
| Deployment | Docker, Docker Compose, Gunicorn (one gevent worker), Caddy |
| CI/CD | GitHub Actions (unit + integration tests, opt-in Docker Hub push, tag-driven release to GHCR) |
| Testing | pytest, Playwright |
## Project Structure

```
Ragnar-Lab-Playground/
├── app/                          # Flask application package
│   ├── __init__.py               # App factory (create_app); it starts no background work
│   ├── config.py                 # Configuration from env vars; startup validation
│   ├── production_policy.py      # Production rules for secrets, VPN and security settings
│   ├── models.py                 # SQLAlchemy models
│   ├── auth.py                   # Authentication routes & decorators
│   ├── password_reset_links.py   # Admin-issued, single-use, expiring reset links
│   ├── backends/                 # VMBackend contract + registry; proxmox.py, aws.py, gcp.py adapters; template_spec.py, network_slots.py, cloud_admission.py, cloud_common.py
│   ├── vm_provisioning.py        # Backend-generic create/destroy: admit, router, slot network, create
│   ├── proxmox_service.py        # Proxmox API wrapper
│   ├── template_manager.py       # templates.yaml loader & validator
│   ├── vlan_allocator.py         # VLAN pairs for students, groups and KOTH games; the recorded VLAN layout
│   ├── network_protection.py     # Protected group/KOTH internal VLANs, recorded by apply_headscale_policy.sh
│   ├── lab_jobs.py               # Launches and destroys that run after the request is answered
│   ├── lab_destroy.py            # The work of a destroy job
│   ├── lab_view.py               # The running labs, as the pages show them
│   ├── lab_job_view.py           # Which jobs a person sees, and in which words
│   ├── lab_terminal.py           # The text about each lab, to which lines are only added
│   ├── lab_start.py              # Login facts of a machine: connect and start_here
│   ├── lab_topology.py           # Which networks a machine is on, and the path to it
│   ├── launch_claims.py          # Launches whose outcome is not settled
│   ├── page_context.py           # The list of pages, navigation and status bar
│   ├── orphan_reaper.py          # Sweep of Proxmox guests and cloud resources that have no record
│   ├── tasks.py                  # Background tasks (expiry, cleanup, idle cloud routers, alerts)
│   ├── coordination.py           # Admission, VMID and reset-limiter state shared through the database
│   ├── alert_outbox.py           # Transactional outbox for operator alerts
│   ├── untracked_survivors.py    # Durable list of failed-deploy guests while the database is down
│   ├── concurrency.py            # Bounded fan-out under gevent or threads
│   ├── koth_scorer.py            # KOTH scoring tick, claim capture, scheduler
│   ├── koth_scanner.py           # KOTH TCP service probe and claim-beacon read
│   ├── koth_scoring.py           # Pure KOTH scoring math
│   ├── koth_events.py            # KOTH Server-Sent Events fan-out
│   ├── koth_layout.py            # Deterministic KOTH network-map layout
│   ├── utils.py                  # Shared utilities
│   └── routes/                   # Modular route blueprints
│       ├── __init__.py           # Blueprint aggregation
│       ├── admin.py              # Admin endpoints (students, assignments, bulk ops, test alerts)
│       ├── student_groups.py     # Student groups and the YAML preview/apply
│       ├── koth.py               # KOTH blueprint root
│       ├── koth_admin.py         # KOTH game CRUD, deploy, flags, tokens
│       ├── koth_player.py        # KOTH player page, state, my-team, flag submit, SSE stream
│       ├── labs.py               # /api/labs, /api/jobs, clearing a launch
│       ├── node_resources.py     # Cluster node monitoring
│       ├── pages.py              # HTML page rendering
│       ├── templates.py          # Deployment group listing with restriction filter
│       ├── utils.py              # Route helper functions
│       ├── vm_creation.py        # Parallel VM creation (individual, group and KOTH deploys)
│       ├── vm_lifecycle.py       # Extend & destroy
│       ├── vm_listing.py         # /api/vms
│       └── vm_status.py          # Time-remaining queries
├── static/
│   ├── css/                      # tokens, base, layout, components, pages/
│   ├── js/                       # core/ (shared), views/ (JSON to markup), pages/ (events and requests)
│   └── fonts/                    # JetBrains Mono and IBM Plex Sans, with their licenses
├── templates/                    # Jinja2: layout/, partials/, macros/, pages/
├── tests/                        # pytest suite (tests/README.md)
│   ├── backends/                 # Backend contract suite; AWS/GCP adapters against in-memory provider fakes
│   ├── live/                     # Opt-in runs against real Proxmox, AWS and GCP (tests/live/README.md)
│   ├── preview/                  # The portal with pretend data, and the page checker
│   └── integration/              # Playwright browser tests (tests/integration/README.md)
├── scripts/                      # Operations, migrations, jumpbox and Headscale tooling (scripts/README.md)
│   ├── systemd/                  # Database backup service and timer
│   └── site.env.example          # Workstation operations settings (copy to scripts/site.env)
├── docs/                         # Guides and runbooks (docs/README.md)
├── examples/groups.yaml          # Example student-groups file for the admin YAML upload
├── config/headscale-acl.example.json  # Base Headscale policy the per-student rules are rendered onto
├── .github/workflows/ci.yml      # CI pipeline definition
├── .github/workflows/release.yml # Tag-driven release: GHCR image + GitHub Release
├── docker-compose.yml            # Development environment
├── docker-compose.prod.yml       # Production environment (portal, MySQL, Caddy)
├── docker-compose.release.yml    # Override: run a released GHCR image instead of building
├── docker-compose.droplet.yml    # Override: run the Docker Hub image on a production host
├── docker-compose.hub.yml        # Deploy from Docker Hub (no source needed)
├── docker-compose.local.example.yml  # Override for a local test instance (docs/LOCAL_TEST_INSTANCE.md)
├── docker-compose.test.yml       # Integration test environment
├── docker-compose.preview.yml    # The portal with pretend data, on your own computer
├── Caddyfile                     # Reverse proxy configuration
├── CHANGELOG.md                  # Release history with upgrade notes
├── CONTRIBUTING.md               # Repository rules, conventions and workflow
├── Dockerfile                    # Development image
├── Dockerfile.prod               # Production image (Gunicorn)
├── setup-production.sh           # Interactive production .env wizard
├── run-tests.sh                  # Local unit-test runner
├── templates.example.yaml        # Example lab/deployment group definitions
├── templates.local.example.yaml  # Test-only catalog for a local test instance
├── .env.example                  # Example application settings
├── requirements.txt              # Python dependencies (hash-pinned, generated from uv.lock)
├── run.py                        # Dev entry point
├── run_prod.py                   # Production entry point
└── gunicorn.conf.py              # Gunicorn configuration
```

The image builder that used to live in `scripts/image_build/` is its own public repository,
[`Ragnar-Security/lab-image-builder`](https://github.com/Ragnar-Security/lab-image-builder); this repository keeps only `scripts/sync_template.sh`, which the builder's Proxmox backend also calls.

## Quick Start

The fastest path is Docker Compose. **Do not point a new database at a Proxmox cluster that other people use**: a fresh portal's orphan reaper is on by default and deletes app-named guests it holds no record of, which includes another portal's. For that case follow [docs/LOCAL_TEST_INSTANCE.md](docs/LOCAL_TEST_INSTANCE.md).

```bash
# 1. Clone the repository
git clone git@github.com:Ragnar-Security/Ragnar-Lab-Playground.git
cd Ragnar-Lab-Playground

# 2. Create operator-owned configuration
cp .env.example .env
cp templates.example.yaml templates.yaml
# Edit both files for your Proxmox cluster and site
# (AWS or GCP labs: docs/CLOUD_BACKENDS.md)

# 3. Start everything
docker compose up -d --build

# 4. Open http://localhost:5001
#    Set ADMIN_LOGIN_ID and ADMIN_PASSWORD explicitly before sharing the instance
```

This runs `main`, which can be ahead of the latest release. To run a tagged release instead, use "Install from a release".

## Install from a release

Each `vX.Y.Z` release publishes a container image,
`ghcr.io/ragnar-security/lab-playground:X.Y.Z`, for linux/amd64 and
linux/arm64, with build provenance and an SBOM. The highest stable release
also moves the GHCR tag `latest`, and the highest of each `X.Y` line moves
`X.Y`. Only a release tag ever moves a GHCR tag: nothing on `main` does (the
Docker Hub image below is a different image with its own `latest`). The
[GitHub Release](https://github.com/Ragnar-Security/Ragnar-Lab-Playground/releases)
carries the upgrade notes and a deploy bundle: the production Compose stack,
the `docker-compose.release.yml` override, the Caddy configuration, example
configuration files, the backup script and every migration. No git checkout
is needed.

```bash
# Replace X.Y.Z with the release you chose.
# Verify the download and the image (GitHub CLI)
sha256sum -c SHA256SUMS
gh attestation verify lab-playground-X.Y.Z-deploy.tar.gz \
  -R Ragnar-Security/Ragnar-Lab-Playground \
  --signer-workflow Ragnar-Security/Ragnar-Lab-Playground/.github/workflows/release.yml \
  --source-ref refs/tags/vX.Y.Z
gh attestation verify oci://ghcr.io/ragnar-security/lab-playground:X.Y.Z \
  -R Ragnar-Security/Ragnar-Lab-Playground \
  --signer-workflow Ragnar-Security/Ragnar-Lab-Playground/.github/workflows/release.yml \
  --source-ref refs/tags/vX.Y.Z

tar -xzf lab-playground-X.Y.Z-deploy.tar.gz
cd lab-playground-X.Y.Z
cp .env.example .env              # then edit, and add:
#   COMPOSE_FILE=docker-compose.prod.yml:docker-compose.release.yml
#   LAB_PLAYGROUND_VERSION=X.Y.Z
cp templates.example.yaml templates.yaml
python3 scripts/preflight_env.py .env
docker compose up -d
```

The `.env.example`, `templates.example.yaml`, `CHANGELOG.md` and `DEPLOY-FROM-RELEASE.md` in the bundle are the ones of that release, not of `main` (the bundle carries no other docs; read the rest at that release's tag): settings and steps described here that `CHANGELOG.md` lists under `[Unreleased]` are not in it.

`DEPLOY-FROM-RELEASE.md` in the bundle has the full steps, including upgrades
and rollback. Before upgrading, read the `### Upgrade notes` of every release
in [CHANGELOG.md](CHANGELOG.md) since your version. `/auth/health` reports the
running `version` and, for release images, the git `revision`. Maintainers:
[docs/RELEASING.md](docs/RELEASING.md).

## Deploying from Docker Hub

Docker Hub publishing is opt-in: `.github/workflows/ci.yml` pushes
`<DOCKERHUB_USERNAME>/<IMAGE_NAME>` only when the repository variable
`PUBLISH_DOCKERHUB` is `true`, and then on a push to `main` that CI accepts (not for a prose-only push, and both required checks must pass), with the tags
`latest`, `main` and the commit SHA. These tags follow `main`, **not** the
releases (the GHCR image above); `docker-compose.hub.yml` runs `:latest`, and
`docker-compose.droplet.yml` runs `${IMAGE_TAG:-latest}`, so set `IMAGE_TAG` to
a commit SHA for a reproducible deploy.

Deploy without cloning the repository. This stack serves plain HTTP and binds
the app to `127.0.0.1:5001` only, so it is not a complete production
deployment by itself: put a TLS reverse proxy in front of it (see `Caddyfile`
and `docker-compose.prod.yml` for the hardened setup) before exposing it:

1. Create a directory with your config files:
   ```bash
   mkdir lab-playground && cd lab-playground
   ```

2. Create your `.env` file with required settings (see `.env.example` in the repository)

3. Copy `templates.example.yaml` to `templates.yaml` and configure your labs

4. Download the compose file:
   ```bash
   curl -o docker-compose.yml https://raw.githubusercontent.com/Ragnar-Security/Ragnar-Lab-Playground/main/docker-compose.hub.yml
   ```

5. Deploy:
   ```bash
   docker compose up -d
   ```

For production, use the hardened compose file, which builds from your
checkout (add `docker-compose.release.yml` to run a release image instead):

```bash
./setup-production.sh          # interactive setup wizard
# Every later command is then plain `docker compose`.
grep -q '^COMPOSE_FILE=' .env || printf '\nCOMPOSE_FILE=docker-compose.prod.yml\n' >> .env
docker compose up -d --build
curl https://<SITE_DOMAIN>/auth/health    # Caddy serves it; the app's port 5000 is not published
```

## Site configuration

Real hostnames, IP addresses, usernames, credentials, node names, storage
pools, VMIDs, and cloud account, project, VPC, image and router identifiers
belong only in operator-owned untracked configuration. Start
from the committed examples; never put a deployment's values in a tracked
file.

### Untracked files

| File | Create from / purpose |
|------|------------------------|
| `.env` | Copy `.env.example`; application, database, Proxmox, cloud backend, proxy, and image settings |
| `templates.yaml` | Copy `templates.example.yaml`; deployment groups, each group's backend, node/storage mappings, template VMIDs, and cloud images and sizes |
| `docker-compose.cloud.yml` | Optional; cloud credentials for a portal host without an instance role or metadata-server identity. Copy the snippet for your clouds from `docs/CLOUD_BACKENDS.md` and name it in `COMPOSE_FILE` |
| `scripts/site.env` | Copy `scripts/site.env.example`; workstation operations and remote-host settings |
| `config/headscale-acl.json` | Copy `config/headscale-acl.example.json`; deployment-specific Headscale users and hosts, and the base `scripts/apply_headscale_policy.sh` renders the per-student rules onto |
| `data/students_merged.csv` | Generated roster with student records and live VPN credentials; never commit it |

When upgrading a deployment from a revision that tracked `templates.yaml`,
copy every operator file (`templates.yaml`, `data/students_merged.csv`, and
`config/headscale-acl.json`) into a `0700` directory outside the checkout
before pulling the cutover, then restore them. A pull that removes a tracked
file is not a configuration backup. The container runs as uid 1000, so
`templates.yaml` must be readable (`chmod 644`). Add the new `.env` keys
before pulling a compose file with new `${VAR:?}` requirements, run
`python3 scripts/preflight_env.py .env`, and keep the checkout directory name
(or set `COMPOSE_PROJECT_NAME`) so Compose reuses the database volume. The
full procedure is "Migrating an existing checkout to this repository" in
`docs/PRODUCTION_DEPLOYMENT.md`; it requires the Docker Compose v2 plugin.

### Application, proxy, and image environment

These values normally live in `.env`:

| Variable | Purpose / default |
|----------|-------------------|
| `TEMPLATES_FILE` | Deployment-group YAML path; defaults to `templates.yaml` relative to the app root |
| `SITE_NAME` | Displayed site title; defaults to `Lab Playground` |
| `SITE_BRAND_TAG` | Short label in front of the title; defaults to empty |
| `SITE_ORG` | Organization, shown on the sign-in form and in the keys help; defaults to empty |
| `SUPPORT_CONTACT` | Whom to ask for help: one line. An e-mail address becomes a mail link, anything else is shown as text. It appears as "Help: ..." on sign-in, registration and password reset, and on My labs under a launch or destroy that failed or is not confirmed. Defaults to empty, which shows nothing |
| `VPN_LOGIN_SERVER` | Optional Tailscale/Headscale login-server URL, including its scheme (`https://vpn.example.edu`), shown in student instructions; when unset, the UI omits the `--login-server` flag |
| `VPN_MODE` | How students reach labs: `headscale` (default; the vpn page shows Tailscale setup and each student's Headscale key), `external` (a VPN the portal does not run, such as AWS Client VPN or a site-to-site link; needs `VPN_INSTRUCTIONS_URL` or `VPN_INSTRUCTIONS`, never shows a Headscale key) or `none` (students are already on a network routed to the labs; no VPN instructions). Labs stay private in every mode. Anything else fails startup. Outside `headscale`, `AWS_CLIENT_CIDRS` is required when `aws` is enabled (`docs/CLOUD_BACKENDS.md`, "Using another VPN" and "No VPN (internal network)") |
| `VPN_NAME` | `external` mode: the name students see; defaults to `the course VPN` |
| `VPN_INSTRUCTIONS_URL` / `VPN_INSTRUCTIONS` | `external` mode: an http(s) link to your connection guide and/or a short plain-text note (shown escaped, never as HTML) |
| `SITE_DOMAIN` | Public hostname consumed by Caddy |
| `ACME_EMAIL` | ACME contact address consumed by Caddy |
| `ADMIN_PASSWORD` | Bootstrap admin password; production refuses one that is missing, a known default, or shorter than 16 characters when the account is about to be seeded (see `SEED_ADMIN_ACCOUNT`) |
| `SEED_ADMIN_ACCOUNT` | Whether `init_db` creates the generic `ADMIN_LOGIN_ID` account when it does not exist; defaults to `true`. Set `false` when staff use personal accounts listed in `ADMIN_USERS`; `ADMIN_PASSWORD` is then not required, in production or by `scripts/preflight_env.py`. It never deletes or changes an account that already exists. To retire an existing generic account, sign in as another admin and `PUT /admin/students/<id>` with `{"disabled": true}` (the same toggle as the Admin Dashboard's student list). Anything other than a recognised boolean fails startup |
| `PROXMOX_HOST` | Proxmox API hostname or IP; the Proxmox settings are required only while `proxmox` is in `ENABLED_BACKENDS` |
| `PROXMOX_USER` / `PROXMOX_PASSWORD` | Password authentication (development) |
| `PROXMOX_TOKEN_ID` / `PROXMOX_TOKEN_SECRET` | API token authentication (production) |
| `PROXMOX_VERIFY_SSL` | Verify the Proxmox API TLS certificate; defaults to `true`. Set `false` only for a self-signed Proxmox reached over a private tunnel (startup logs a warning); prefer `PROXMOX_CA_BUNDLE` |
| `PROXMOX_CA_BUNDLE` | Path to a PEM CA certificate, inside the container, used to verify Proxmox; startup fails if the file is missing |
| `SECRET_KEY` | Flask session signing key. Production refuses to start when it is missing, empty, a value published in the repo's examples or docs, or shorter than 32 characters |
| `SELF_SERVICE_PASSWORD_RESET` | Student self-service password reset (roster SIS ID check, rate limited); defaults to `false`, which returns 404 and tells students to ask an administrator for a reset link. `true` lets anyone who knows a student's login and SIS ID reset that password; enable only if that risk is acceptable. Admin-issued reset links (see "Password recovery") work either way |
| `PASSWORD_RESET_TOKEN_TTL_MINUTES` | Lifetime of an admin-issued password reset link, in minutes; defaults to `60`. Values below `1` fall back to the default |
| `TRUSTED_PROXY_HOPS` | Number of reverse proxies whose `X-Forwarded-For` is trusted; `1` behind the bundled Caddy (set by `docker-compose.prod.yml`), `0` (default) when exposed directly. Behind a proxy, `0` makes all clients share one sign-in attempt limit |
| `SESSION_COOKIE_SECURE` | Secure flag on the session cookie; defaults to on in production, off otherwise. `docker-compose.prod.yml` deliberately does not pass it (forced on in production behind Caddy) |
| `SESSION_COOKIE_HTTPONLY` | HttpOnly flag; defaults to `true`. Not passed by `docker-compose.prod.yml`; forced on in production |
| `SESSION_COOKIE_SAMESITE` | `Lax` (default), `Strict` or `None`; an invalid value fails at startup |
| `PERMANENT_SESSION_LIFETIME` | Session lifetime in seconds; defaults to `7200` |
| `DATABASE_URL` | SQLAlchemy connection string; production refuses an empty or published database password (also checked for `MYSQL_PASSWORD`) |
| `ADMIN_LOGIN_ID` | Bootstrap admin login ID |
| `ADMIN_USERS` | Comma-separated admin login IDs |
| `FLASK_ENV` | `development` or `testing` relax the production checks; any other value, including none, is production |
| `ENABLE_LOAD_BALANCING` | Global load-balancing toggle; defaults to `false` (`.env.example` turns it on) |
| `FIXED_NODE` | Default node when load balancing is off; may not be `aws` or `gcp`, the names cloud admission reserves under |
| `LAB_BRIDGE` | Proxmox bridge for every lab NIC; default `vmbr0`; only a staging portal on an isolated bridge changes it (`docs/STAGING.md`). Startup refuses a value that is not an interface name, because it is spliced into the Proxmox `netN` strings |
| `VMID_RANGE` | `<min>-<max>` (100 to 999999999) that this portal allocates VMIDs from; unset means above the cluster's highest VMID. Inside a range the allocator ignores every VMID outside it and refuses a deployment that would pass `<max>`; an invalid value fails startup. Choose a range below the cluster's highest VMID: a guest above another portal's high-water mark raises that portal's next VMIDs for good (`app/proxmox_service.py`, `get_next_available_vmid`) |
| `CPU_THRESHOLD` / `MEMORY_THRESHOLD` | Global resource thresholds in percent; default `80.0` and `85.0` |
| `DISTRIBUTED_VM_LOCKS` | Serialize each VMID's stop/delete/retire across gunicorn workers with MySQL `GET_LOCK`; defaults to `false`, which uses an in-process lock only, enough for the single production worker. Set `true` before running more than one worker; each lock holder then uses a second database connection |
| `ENABLED_BACKENDS` | Comma list of `proxmox`, `aws`, `gcp` (no other backend exists); unset or empty means `proxmox`. Startup refuses an unknown name, an empty entry and the missing settings of an enabled backend |
| `LAB_SITE_ID` | Ownership marker on every cloud resource this portal creates (a tag or label where the provider has one, a validated site-scoped name for GCP networks and firewall rules); required when `aws` or `gcp` is enabled. The orphan reaper deletes resources carrying it that no record owns, so two portals sharing one value would sweep each other's machines |
| `VLAN_BANDS` | The one VLAN layout, `name:first-last:offset:third` bands (default `entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4`); VLAN N in a band is `10.<N-offset>.<third>.0/24`. The student pairs, the group pools, the roster cap (the entry band's size), the jumpbox's subnets and the Headscale policy all derive from it; set the same value in `scripts/site.env`. Startup refuses a layout without exactly one `entry`, `internal`, `group-entry` and `group-internal` band, overlapping bands, an `internal` band of a different size than `entry`, a `group-internal` band smaller than `group-entry`, an invalid tag or address, a tag above cloud slot 500 with `aws`/`gcp` enabled, a stored student pair outside the `entry`/`internal` bands, and, while any student pair is stored, a layout different from the one recorded in the database. Change a recorded layout between terms with `scripts/accept_vlan_layout.py` (dry run by default; `docs/JUMPBOX.md`, "Address plan"; `docs/INTERNAL_VLAN_ROLLOUT.md`, section 2). The old `JUMPBOX_VLAN_BANDS` and `GROUP_*_VLAN_*` settings are no longer read |
| `AWS_*` / `GCP_*` | Region and zone, lab VPC or network, lab CIDR, the mandatory `AWS_MAX_VMS` / `GCP_MAX_VMS` cap, router idle minutes and timeouts; each is described in `.env.example`. `AWS_CLIENT_CIDRS` lists the networks AWS labs admit (default: the tailnet, only under `VPN_MODE=headscale`). `AWS_ROUTER_INSTANCE_ID` and `GCP_ROUTER_INSTANCE` are optional: empty means no subnet router, which the portal then never starts or waits for. Credentials come from boto3's standard chain and Application Default Credentials (`docs/CLOUD_BACKENDS.md`) |
| `ACCESS_NOTE_PROXMOX` / `ACCESS_NOTE_AWS` / `ACCESS_NOTE_GCP` | Optional line of plain text on each running lab of that backend on My labs, for sites where students reach it differently; empty shows nothing |
| `ORPHAN_REAPER_ENABLED` / `ORPHAN_REAPER_DRY_RUN` | The orphan reaper's switch (default `true`) and log-only mode (default `false`); an empty value counts as unset. `ORPHAN_REAPER_GRACE_MINUTES` (default `60`), `ORPHAN_REAPER_MAX_PASS_SECONDS` (`120`) and `ORPHAN_REAPER_MAX_PASS_GUESTS` (`10`) bound a sweep |
| `ALERT_DISPATCH_MAX_PASS_SECONDS` / `ALERT_DISPATCH_MAX_PASS_ALERTS` | Budget of one alert-delivery pass; defaults `20` and `50` |
| `KOTH_*` | Defaults for new King of the Hill games and the scoreboard stream (`KOTH_DEFAULT_CLAIM_MODE`, `KOTH_DEFAULT_SCAN_INTERVAL_SEC`, `KOTH_STREAM_REVALIDATE_SEC`, ...); the table is in `docs/KING_OF_THE_HILL.md`, "Configuration reference". Every shipped Compose file passes them from `.env`; one left unset keeps its default |
| `SMTP_*` / `ALERT_WEBHOOK_*` | Alert notification settings |
| `DOCKERHUB_USERNAME` | Docker Hub namespace |
| `IMAGE_NAME` | Image repository name; defaults to `lab-playground` |

CI reads `vars.DOCKERHUB_USERNAME` and `vars.IMAGE_NAME`, plus
`secrets.DOCKERHUB_TOKEN`. Publishing remains disabled unless
`vars.PUBLISH_DOCKERHUB == 'true'`.

### Workstation operations environment

The file is optional; operations scripts source it when present, while
exported environment variables take precedence. Scripts fail fast and name
any required value that is missing.

| Variable | Purpose |
|----------|---------|
| `PORTAL_HOST` | SSH destination for the portal host |
| `PORTAL_DIR` | Portal checkout directory |
| `PORTAL_COMPOSE` | Portal Compose filename |
| `PORTAL_APP_CONTAINER` | Portal application service/container |
| `HEADSCALE_HOST` | SSH destination for the Headscale host |
| `HEADSCALE_DIR` | Headscale deployment directory |
| `HEADSCALE_KEEP_USER` | Infrastructure user preserved at term changeover and never rotated |
| `HEADSCALE_STAFF` | Comma-separated staff users preserved at term changeover and never rotated |
| `EMAIL_DOMAIN` | Student email domain used while building the roster |
| `REMOTE_BACKUP_DIR` | Remote directory for changeover backups |
| `KEY_DAYS` | Lifetime of new student pre-auth keys (for example `150d`), used by changeover and key rotation |
| `JUMPBOX_SSH` | SSH destination of the jumpbox (for example `ubuntu@<jumpbox-mgmt-address>`). With the proxmox backend, `apply_headscale_policy.sh --apply`, its `--preflight` (which `term_changeover.sh --apply` runs before stage 1) and `headscale_peer_watchdog.sh` read `tailscale status --json` there to check that every roster device is a jumpbox peer. Required on a Proxmox site; a cloud-only site needs neither this nor `JUMPBOX_PEER_WAIT` |
| `JUMPBOX_PEER_WAIT` | Seconds to wait for the jumpbox to list every roster device after a reload, before restarting Headscale once (default `60`) |
| `HEADSCALE_WATCHDOG_MIN_RESTART_INTERVAL`, `HEADSCALE_WATCHDOG_STATE`, `HEADSCALE_WATCHDOG_VERBOSE` | `headscale_peer_watchdog.sh`: at most one Headscale restart per this many seconds (default `1800`), the file recording the last one, and whether the journal names missing devices and their logins (`1`) or only counts them (default `0`) (`docs/JUMPBOX.md`, "Headscale peer watchdog") |
| `HEADSCALE_URL` | Login-server URL the jumpbox joins |
| `JUMPBOX_NODE` | Proxmox node on which to create the jumpbox |
| `JUMPBOX_STORAGE` | Proxmox storage for the jumpbox |
| `JUMPBOX_VMID` | VMID of the jumpbox; outside the portal's VMID range |
| `JUMPBOX_SSH_PUBKEY` | Public-key file on the node, installed by cloud-init for `JUMPBOX_ADMIN_USER` (default `ubuntu`) |
| `JUMPBOX_SSH_STAFF_IPS` | Comma-separated staff tailnet IPv4/IPv6 addresses allowed to SSH to the jumpbox with `jumpbox_configure.sh --ssh-staff-only` (management interface and loopback are always allowed; see `docs/JUMPBOX.md`) |
| `JUMPBOX_*` (others) | Optional VM shape, NICs, VLAN bands, DHCP, Tailscale and monitoring settings, with defaults, listed in `scripts/site.env.example` and `docs/JUMPBOX.md` |
| `JUMPBOX_CREDENTIALS_DIR`, `JUMPBOX_CREDENTIALS_FILE` | Where `jumpbox_accounts.sh create` writes the random per-user passwords: a new mode-0600 file in the directory (root-owned, mode 0700, default `/root/jumpbox-credentials`), or the named file, which must not exist yet. Users must change the password at first login |

### `templates.yaml` -- lab definitions and VM timing

All VM timing lives here (not in `.env`). Each deployment group defines:

```yaml
deployment_groups:
  - display_name: "Homework 2 - Active Recon"
    description: "Active reconnaissance lab."
    enabled: true
    uptime_minutes: 120        # initial VM lifetime
    extend_time_minutes: 60    # added on each extend
    load_balancing:
      enabled: true
      cpu_threshold: 80.0
      memory_threshold: 85.0
    templates:
      - name: "hw2-active-recon"
        type: "qemu"
        entry_point: true      # entry VLAN NIC (net0) plus internal NIC (net1); IP shown to student
        internal_nic: false    # QEMU templates only: single-homed, entry VLAN only
        memory: 2048
        cores: 1
        template_locations:
          node1: 116           # VMID on node1
          node2: 117           # VMID on node2
```

NIC rules for QEMU templates. An LXC entry point always gets both NICs, and `internal_nic` is ignored:

- An **entry point** machine gets `net0` on the student's entry VLAN and `net1` on the student's internal VLAN, unless it sets `internal_nic: false`, which leaves it with the entry NIC only. Set `internal_nic: false` on a single-machine lab: the jumpbox serves the internal VLANs, so a second NIC means a second lease and a second address.
- A **plain machine** (no `entry_point`) gets one NIC, `net0` on the internal VLAN. Never set `internal_nic` on it.
- The portal rewrites `net0` on every clone, then rewrites `net1` to the internal VLAN (an entry point) or deletes it (a plain machine, or an entry point with `internal_nic: false`), so build templates with one NIC.

The disabled `two-machine-individual-example` group in `templates.example.yaml` shows an entry point beside a plain machine.

Optional keys of a machine change only what the portal shows. An older release ignores them.

| Key | Meaning |
|---|---|
| `connect` | `{protocol, port, username}`. `protocol` is `ssh`, `rdp`, `http`, `https` or `none` (no login); `port` 1-65535, by default that of the protocol |
| `start_here` | The first command shown instead of the one that follows from `connect`: one line of at most 200 characters, with `{address}` and `{username}`, for example `nmap -Pn {address}` |
| `mask_ip` | `true`: students see only the start of the address (`10.101.4.xxx`), and none in a King of the Hill game |

Without `connect` or `start_here` My labs shows the address only; a command is never guessed. Values that cannot be used are reported as `config_errors`.

At startup the portal only requires `templates.yaml` to load as a YAML mapping. `validate_template_config()` (`app/template_manager.py`) checks the groups' structure: a `group_mode` group needs one `entry_point` machine, a group's backend must be known, enabled and the same for every machine, a cloud machine needs its `aws:` or `gcp:` block, `koth_mode` groups stay on Proxmox, node names `aws` and `gcp` are reserved, and unknown top-level group keys are warnings. Admins see the errors on the settings page, and as `config_errors` in the `/templates` response. Nothing checks the template VMIDs against Proxmox before a student deploys, so test each group once as a student.

`deploy_order` at the top of the file (or on one group) lists backends with thresholds, for example Proxmox up to 80 % memory, then AWS up to 30 machines, then Google Cloud. A lab lands as a whole on the first backend that answers and has room. Groups with `backend:` and KoTH groups do not follow it. See "Deploy order" in `docs/CLOUD_BACKENDS.md`.

Without `deploy_order`, a group runs on Proxmox unless it, or one of its machines, sets `backend: aws` or `backend: gcp`. Every machine of a group must resolve to the same backend, that backend must be in `ENABLED_BACKENDS`, and `koth_mode` groups stay on Proxmox. A cloud machine takes its image and size only from its own `aws:` (`image_id`, `instance_type`) or `gcp:` (`image`, `machine_type`) block, with `disk_gb` defaulting to 20; `memory`, `cores`, `template_locations` and `load_balancing` apply to Proxmox only. The disabled `multi-backend-example` group in `templates.example.yaml` describes one machine for all three backends. A group that breaks these rules is refused at create, and the admin template listing reports why.

## Student Management

### Whitelist import (Canvas CSV)

```bash
python scripts/import_students.py data/students.csv
```

The CSV is either a full Canvas gradebook export (`Student`, `ID`, `SIS User ID`, `SIS Login ID`, `Section`, ...) or the simplified form with just `SIS User ID` and `SIS Login ID`; an optional `headscale_key` column carries each student's pre-auth key (`scripts/import_students.py`). The import script pre-assigns entry VLAN tags from the `entry` band and internal VLAN tags from the `internal` band of `VLAN_BANDS` (100-199 and 200-299 by default), and exits without importing anything when the `entry` band has no free pair left. Between terms use `scripts/term_changeover.sh` (`docs/TERM_CHANGEOVER.md`) instead of importing by hand.

### Registration flow

1. Admin imports student CSV into the whitelist table.
2. Student navigates to `/register` and enters their Canvas login ID, their nine-digit SIS User ID, and a password (the API also accepts an optional email).
3. The system verifies the login ID exists in the whitelist and that the SIS User ID matches the whitelist row before allowing registration; a row without a SIS User ID cannot register. Every refusal carries the same message, and repeated failures are limited (`docs/AUTHENTICATION.md`, "Attempt limits").
4. On first login the student sees all enabled, unrestricted labs.

### Account lifecycle

Admins can disable a student account via `PUT /admin/students/<id>` with `{"disabled": true}`. Disabled students cannot log in or manage VMs until re-enabled.

### Student groups and group labs

A deployment group with `group_mode: true` (it needs exactly one `entry_point` machine) is deployed once per **student group** instead of once per student. Admins create groups on the groups page (`POST /admin/groups`) or apply a YAML file with preview then apply (`/admin/groups/yaml/preview`, `/admin/groups/yaml/apply`; format in `examples/groups.yaml`). Each group gets an entry and an internal VLAN from the `group-entry` and `group-internal` bands of `VLAN_BANDS`, or explicit tags. A student who belongs to a group sees group labs and deploys one for the group; a group runs one deployment at a time, and any member may destroy it. A student in no group sees no group labs. An admin deploys a group lab for a student group, or for themselves (see "Trying a group lab as staff"). On Proxmox, a group lab starts only once its internal VLAN is recorded as protected (see "Per-student Headscale policy"); players reach it through the entry host.

#### Trying a group lab as staff ("Just me")

When an admin selects a group-mode lab on the launch page, the page asks who it
is for. Nothing is preselected, and `/create` refuses a request that does not
say.

| Choice | `/create` | Where it runs | Who sees it |
|---|---|---|---|
| A student group | `group_slug=<slug>` | the group's networks | the group's members and admins |
| Just me | `deploy_for=me` | the admin's own networks | admins |

"Just me" is an ordinary individual lab: machines are named
`student-<login>-<machine>`, it counts against every capacity limit, it expires
and can be extended like any lab, and launching it again while it runs changes
nothing. If only some of its machines are there, or the lab has gained one since,
a launch changes nothing and fails until you destroy the copy. A group's copy of
the same lab is not affected.

- The admin's account needs its own lab networks. The bootstrap admin has none
  (`docs/AUTHENTICATION.md`, "Lab networks").
- On your own networks your VPN also reaches the lab's internal machines. On
  Proxmox, the members of a group reach those only through the entry host; on a
  cloud they reach them directly.
- A lab that needs several people sets `requires_group: true`. "Just me" is then
  not available, and neither is it for a KOTH arena with `group_mode: true`.
- A student cannot use this: `/create` answers 403 to any request from a
  student that names a group or sends `deploy_for`.
- Destroy a person's staff-only labs before you remove their admin role. Their
  own copy is hidden from the account at once, but the person can reach its
  machines over the VPN until an admin destroys it or it expires. A group lab
  that is not staff-only stays with the account as its own lab.

#### Staff-only labs (`admin_only`)

A group-mode lab with `admin_only: true` is deployed by staff, never by
students. Students do not see it on the launch page, and a direct `/create`
for it answers 403 "This lab is not available to you." An admin deploys it
from the launch page, either for a student group, whose networks its machines
land on as a group lab's would, or with "Just me" on the admin's own networks.
Students do not see an admin's own copy.

**What members see.** A copy that staff launch for a group is meant for its
members: they see it and reach its entry host. They see the lab on My labs,
with its machines and time remaining, marked "managed by staff".
Extend and Destroy are not offered, and the server answers 403 "This lab is
managed by staff." to anyone but an admin. Students outside the group do
not see it. A staff-only lab does not take the group's own lab slot, so the
members can still deploy their ordinary group lab beside it. An admin can
run one live copy of a given staff-only lab per group.

**The protection is on the deployment, not the catalog.** Each machine's
record carries `staff_managed`, set when staff deploy it and never changed.
Renaming the group in `templates.yaml`, removing `admin_only` or deleting
the group leaves live deployments protected until an admin destroys them or
they expire. The catalog key only decides who can see and deploy the lab. The
reverse holds too: a lab that already runs when you add `admin_only` keeps its
owner, who still sees, extends and destroys it. Destroy the running copies
before you make a lab staff-only.

**Name rules.** The catalog check (the admin's template listing, and
`/create`) refuses:
- a value that is not `true` or `false` (`admin_only: "yes"`, or an empty
  `admin_only:`); until it is fixed, the group is treated as staff-only;
- `admin_only: true` without `group_mode: true` (literally `true`). A group-mode
  launch always says where the lab lands; an individual lab would land on the
  networks of whoever launched it;
- `admin_only` together with `koth_mode` (a KOTH game shows its lab and
  boxes to every player; KOTH also refuses such a group);
- a `/` in the display name;
- a machine name that another group-mode lab also uses, because both would
  deploy as `group-<slug>-<machine>` into the same group.

A deploy never treats another lab's machine as its own. If a machine name it
would create belongs to a different lab (its record, or a failed deploy's
entry still waiting in the survivor fallback file), `/create` answers 409
"Another lab already uses the machine name …" and destroys nothing. The same
holds for every Proxmox guest without a record, whatever its notes say. Ownership
is checked again right before each destroy, and when the provider inventory
or the survivor files cannot be read, `/create` refuses with 503 and changes
nothing.

**Rolling back to a release without `admin_only`** (1.1.0 ignores the key,
so it would show these labs to students and let members destroy them):
1. have an admin destroy every live staff-managed deployment, and make sure
   no line in the failed-deploy fallback files (`UNTRACKED_SURVIVORS_FILE`,
   by default under `data/`, and the same path with `.importing` appended)
   carries `"staff_managed": true`: let the portal import such a line and
   destroy the deployment, or destroy the guest by hand and remove the line;
2. switch to a `templates.yaml` without the `admin_only` groups;
3. stop the portal for the switch, then start the previous version;
4. keep the migrated database and `data/`. Restore the pre-upgrade backup
   only when a migration itself failed and nothing has been written since.

### Changing the VLAN layout

The portal records the `VLAN_BANDS` its student pairs were numbered under (table `vlan_layout_record`) and refuses to start on a different value while any pair is stored. To change the layout between terms: set the new `VLAN_BANDS` in `.env` and `scripts/site.env`, run `scripts/accept_vlan_layout.py` as a dry run (it lists every student network that moves), then with `--apply` (it refuses while any VM is live; run both with the portal stopped, for example with `docker compose run --rm`), start the portal, then re-run `jumpbox_configure.sh --apply` on the jumpbox and `scripts/apply_headscale_policy.sh --apply` (without `--apply` it only prints a diff). The complete procedure, with the checks, is `docs/JUMPBOX.md`, "Address plan". The exported pairs are audited with `docker exec <PORTAL_APP_CONTAINER> python scripts/export_network_slots.py | python3 scripts/audit_vlan_pairs.py -`, which must print `ok`. On an upgrade from a release that had no recorded layout, seed it first with `scripts/migrate_add_vlan_layout_record.py --bands '<pre-upgrade layout>'`. The full rollout, with its checks and rollback, is `docs/INTERNAL_VLAN_ROLLOUT.md`.

### Rotating Headscale keys

At the end of a semester, or after a suspected leak, replace every student's
reusable Headscale pre-auth key without changing the roster:

```bash
scripts/rotate_headscale_keys.sh                          # dry run: prints the plan, changes nothing
scripts/rotate_headscale_keys.sh --apply --only <login>   # one account first
scripts/rotate_headscale_keys.sh --apply --yes            # everyone except HEADSCALE_STAFF/KEEP_USER
```

It creates the new keys, replaces `data/students_merged.csv` locally and on the
portal (mode `0640`, group `1000`: the app container's gid), updates both key
columns in the database, and only then expires the old keys, so a failure
part-way leaves every student with a working key. Registered devices stay
connected. `--apply` holds a lock on both hosts for the whole run, so a second
rotation refuses to start. A roster login missing from the portal database
keeps its old key and makes the run exit non-zero unless `--allow-partial` is
given. The portal container must include `scripts/update_headscale_keys.py`.
See `docs/TERM_CHANGEOVER.md`.

### Per-student Headscale policy

`scripts/apply_headscale_policy.sh` (dry run by default; `--apply` installs)
renders a policy in which each roster login reaches only its own entry and
internal slots, its groups' slots and the non-ended KOTH arenas' entry
networks, on every enabled backend. On Proxmox a group's or KOTH arena's
internal network is never granted, in either direction, and the jumpbox drops
the tailnet's traffic to and from it: players reach it only by pivoting
through a host they hold on the entry network (not yet enforced on the cloud
backends or through another VPN). With `--apply` it installs and verifies the
jumpbox's drop before the policy, and records the protected VLANs in the
portal, which starts Proxmox group and KOTH deployments only on recorded ones. It is a snapshot: re-run it after every roster import, group or membership change,
VLAN reassignment, and KOTH game creation or ending. Until then a new student
or member is refused, never let in. `scripts/term_changeover.sh` runs it as its
last stage. Details and rollback: "Apply the Headscale policy" in
`docs/CLOUD_BACKENDS.md`.

### Password recovery

The recommended path is an admin-issued reset link; it needs no mail server.
On the people page, "manage" on a person's row and then "Create reset link"
makes a link and shows it once. Hand it to the student out of band (in
person, the course messaging system). The link:

- works once, and expires after `PASSWORD_RESET_TOKEN_TTL_MINUTES` (default 60);
- stops working when a newer link is created for the same student;
- signs the student out everywhere when used, like logout;
- carries its token in the URL fragment (`/reset-password#token=...`), which
  browsers never send to the server, so it stays out of gunicorn and Caddy
  access logs. The database stores only its SHA-256.

Failed link attempts count against the same per-address limit as
self-service resets. Run `scripts/migrate_add_password_reset_tokens.py` once
on an existing database before using the feature.

The older self-service reset (login ID plus roster SIS ID) stays available
behind `SELF_SERVICE_PASSWORD_RESET`; it is weaker because a SIS ID is not a
secret.

## Lab Assignment Restrictions

By default every enabled deployment group is visible to all students. When an admin assigns even one student to a group, that group becomes restricted -- only assigned students can see and deploy it. Unassigned groups remain visible to everyone.

This means admins can progressively lock down labs as the semester progresses:

1. **No assignments for a group** -- all students see it.
2. **At least one assignment exists** -- only assigned students see it.
3. **Change the list** -- on the Access page, or with `PUT /admin/assignments/lab`: it takes the logins that shall be assigned to one lab together with those that were assigned when you looked. It changes all of them or nothing, and answers 409 with the present list if somebody else has changed it meanwhile.
4. **Open it to everyone** -- the same request with an empty list and `"open_to_everyone": true`.

The filtering happens at query time; the database stores only (user_id, deployment_group_name) pairs. `GET /templates` and `POST /create` apply one rule (`app/lab_access.py`): a student may see and deploy a group only when it is enabled, not `admin_only`, unrestricted or assigned to them, not group-mode unless they are in a student group, and not `koth_mode`. A student who posts the name of any other group to `/create` gets 403 "This lab is not available to you.", the same answer as for a name that does not exist, so a guessed name does not reveal a hidden lab. Admins list every enabled group and can deploy any group, disabled ones included. `/create` decides access again after it has waited for the deploy lock, so a lab assigned to others or disabled meanwhile is refused.

Assignment names match display names exactly, case included. `templates.yaml` must not hold two display names that differ only in case (MySQL compares assignment names ignoring case): the admin template listing reports such a pair as an error, and neither group is listed or deployed, to students or admins, until one is renamed. Assignments name the group by its display name, so **renaming a group in `templates.yaml` requires moving its assignments**: assign the same students to the new name and remove them from the old one. Otherwise the old rows match nothing and the renamed group is unrestricted. For a name that changes only in case, remove the old list first.

**Assignments restrict launching only.** A lab already running is not taken away when it is hidden later: its owner (for a group lab, every member of the group, whoever launched it) still sees it on My labs and can extend or destroy it. Extend and Destroy act on the deployment whose group name matches exactly, and never on KoTH machines, which admins run from the KoTH pages.

## Staff pages

Administrators have five pages more than students:

- **machines** -- every machine, with a filter (`owner:`, `lab:`, `host:`, `node:`, `on:` and plain words), extend by 24 hours and destroy one or several at once, removed machines, the jobs of everybody, and "Not settled" launches with "Clear"
- **people** -- accounts: role, state, and one-time password reset links
- **groups** -- student groups and their members, and a groups YAML (preview, then apply); see "Student groups and group labs"
- **access** -- who may launch each lab, or open it to everyone again
- **settings** -- "Where labs run" (with a `deploy_order`), test alerts through email, webhook, database and file channels, and the problems of the lab catalog
- **King of the Hill** -- the `/admin/koth` page, reached from **koth**: create, deploy, redeploy and end a game, flags, tokens, claim mode (see [docs/KING_OF_THE_HILL.md](docs/KING_OF_THE_HILL.md))

## Cross-Node Template Sync

Each Proxmox node must have a local copy of every template it will clone from. The `sync_template.sh` script automates replication:

```bash
./scripts/sync_template.sh <source_node> <source_vmid> <target_node> [target_storage] [target_vmid]

# Example: copy template 116 from node1 to node2
./scripts/sync_template.sh node1 116 node2 local-zfs
```

The script performs a vzdump on the source node, transfers the backup via SCP, restores it on the target with the next available VMID (or, with `target_vmid`, at that VMID, which must be 8500-8999 and free on every node), and converts it to a template. Update `templates.yaml` with the new VMID after syncing.

Prerequisites: SSH key-based access to both nodes, vzdump/qmrestore installed, sufficient disk space in `/var/lib/vz/dump`.

The source node copies the backup to the target itself, so root on the source node also needs key-based SSH access to root on the target node; keys on your own machine are not enough.

## Testing

### Unit tests

```bash
python -m pytest tests/ -v --ignore=tests/integration
```

Unit tests cover models, config validation, template loading, auth and password reset, API routes, launch and destroy jobs, the pages and their views (run in Node), the staff pages, lab assignments, student groups, VLAN layout and allocation, KOTH (scoring, claim modes, scanner, routes), background tasks, the release tooling and the operations scripts, plus documentation guards (`tests/test_cloud_docs.py`, `tests/test_public_repository.py`). Each test gets its own SQLite database file, and the Proxmox API is mocked; the AWS and GCP adapters run against in-memory provider fakes, and one contract suite in `tests/backends/` holds every backend to the same lifecycle. `tests/live/` checks real Proxmox, AWS and GCP accounts and is skipped unless opted in (`LIVE_PROXMOX=1`, `LIVE_AWS=1`, `LIVE_GCP=1`; `tests/live/README.md`). `./run-tests.sh` runs the unit suite through `uv`; CONTRIBUTING.md names the command to use.

### Integration tests

```bash
# Start the test environment
docker compose -f docker-compose.test.yml up -d --build

# Wait until this prints 200
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:5099/auth/health

# Run Playwright browser tests
python -m pytest tests/integration/ --base-url http://localhost:5099 -v

# Tear down
docker compose -f docker-compose.test.yml down
```

Integration tests use Playwright to exercise real browser flows (sign-in, registration, launching, the staff and game pages) against a containerized instance with a SQLite database and mocked Proxmox host.

### CI/CD pipeline

GitHub Actions (`.github/workflows/ci.yml`) runs on every push to `main` or `features/*` and on pull requests to `main`; a prose-only change runs only the unit tests that read documentation (see CONTRIBUTING.md):

1. **Unit suite** -- installs the locked dependencies with `uv`, checks `requirements.txt` against `uv.lock`, and runs the unit tier (`tests/` without `tests/integration`) on every core. It writes a JUnit report and fails on any skip or expected failure that `tests/accounting.toml` does not allow.
2. **Integration suite** -- builds the Docker test environment while it installs Playwright + Chromium, waits for `/auth/health` to answer 200, runs every browser test in `tests/integration/`, then tears down. It runs in parallel with the unit suite and has no allowed skips.
3. **Test tiers** -- checks that every test collected from the repository root belongs to exactly one of the two tiers.
4. **Unit Tests** and **Integration Tests** -- the required checks. They fail unless the change classifier, their suites and the tier check succeeded, and, on a full run, unless each suite collected exactly its tier's inventory.
5. **Docker Push job** -- opt-in: on a push to `main` that is not prose-only, and only when the repository variable `PUBLISH_DOCKERHUB` is `true`, builds `Dockerfile.prod` and pushes it to Docker Hub as `latest`, `main` and the commit SHA. Requires `vars.DOCKERHUB_USERNAME` (and optionally `vars.IMAGE_NAME`) and `secrets.DOCKERHUB_TOKEN`.
6. **Release** (`.github/workflows/release.yml`) -- on a pushed `vX.Y.Z` (or `vX.Y.Z-rc.N`) tag: checks the tag against the version and the CHANGELOG, reruns this CI on the tag, and, after a maintainer approves the `release` environment, publishes and attests the GHCR image and the deploy bundle and creates the GitHub Release. A manual run is a dry run that publishes nothing. See [docs/RELEASING.md](docs/RELEASING.md).

## API Reference

### Authentication (`/auth` prefix)

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/auth/register` | Register a new student account (whitelist required) |
| POST | `/auth/login` | Log in with credentials |
| POST | `/auth/logout` | Log out current session |
| POST | `/auth/reset-password` | Self-service reset with login ID and SIS ID (only with `SELF_SERVICE_PASSWORD_RESET=true`); success answers `signed_in_as`, the login this browser is signed in as, or `null` |
| POST | `/auth/reset-password/link` | Set a new password with an admin-issued link (`{"token", "password"}`); answers `signed_in_as` too |
| GET | `/auth/me` | Get current user info |
| GET | `/auth/check` | Check authentication status |
| GET | `/auth/health` | Health check for monitoring |

### Pages

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/` | Sign-in form; signed in, it goes on to `/launch`, or to `?next=<page>` |
| GET | `/register`, `/reset-password` | Registration, and a new password |
| GET | `/launch`, `/labs`, `/vpn`, `/koth` | Student pages (`/vpn` redirects to `/launch` with `VPN_MODE=none`) |
| GET | `/machines`, `/people`, `/groups`, `/access`, `/settings`, `/admin/koth` | Staff pages |

### Labs and jobs

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/templates` | Deployment groups you may launch (sign-in required) |
| POST | `/create` | Launch a lab: `deployment_group`, for staff `deploy_for`/`group_slug`, and `request_key` (32 lowercase hex digits; a repeated request finds its first launch). Answers 202 with a job (200 once it has ended). A request with an `Origin` or `Sec-Fetch-Site` header, as every browser sends, must have the key, or it answers 409 and starts nothing; other clients may leave it out |
| GET | `/api/labs` | Running labs of you and your groups; `?scope=all` for staff |
| GET | `/api/jobs` | Launches and destroys that run or are not confirmed, and how the last one of each lab ended: for 24 hours if it failed or destroyed your lab, or else for ten minutes. `terminals`: for each lab the lines that tell everything done with it, until 24 hours after the lab is gone, until you hide them or until its owner launches again. Lines are only ever added; `?after=<id>:<n>`, once for each box, leaves out the lines up to `n`. `?scope=all` for staff also lists unsettled launches |
| POST | `/api/terminals/<id>/hide` | Hide, for you only, what is told about a lab that is gone or did not start |
| POST | `/extend` | Give one launch more time: `launch`, the key from `/api/labs`; only in the last hour |
| POST | `/destroy` | Destroy one launch: `launch`; answers with a job |
| GET | `/time-remaining` | Check VM expiration time |
| GET | `/api/vms` | List VMs (flat, filterable by active status) |
| GET | `/api/vms/<vmid>` | Get detailed info for a single VM |
| GET | `/nodes/resources` | Cluster node resource usage (admin only). Memory fields: `memory_available_gb` (Linux MemAvailable; `total - used` if the node omits it), `memory_linux_free_gb` (Linux MemFree), and `memory_free_gb`, a **deprecated** alias that equals `memory_available_gb`, not MemFree. See [docs/LOAD_BALANCING.md](docs/LOAD_BALANCING.md#monitoring-node-resources) |

A job carries its steps, a state (`running`, `done`, `failed`, `unconfirmed`)
and the closing sentence of a failed or unconfirmed one. Right after the portal
starts, requests that change a lab answer 503 until it knows what the last
process was working on. `/create`, `/destroy` and `/admin/bulk-destroy` answer
500 with `job_id` and no `error` when the work has begun but its state cannot be
shown: look at `/api/jobs`.

### Admin (all require admin role)

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/admin/students` | List students (id, login_id, name, admin flag) |
| GET | `/admin/students/full` | List students with VM counts and full details |
| PUT | `/admin/students/<id>` | Update student (toggle admin, disable/enable) |
| POST | `/admin/students/<id>/reset-link` | Create a one-time password reset link (JSON body required; returned once) |
| GET | `/admin/assignments` | List lab assignments (filter by user_id or group) |
| PUT | `/admin/assignments/lab` | Replace the whole list of one lab: `lab`, `expected` (logins seen), `assigned` (logins wanted), `open_to_everyone` for an empty list; 409 if the list has changed meanwhile |
| GET | `/admin/vms` | List all VMs with optional filters |
| POST | `/admin/bulk-destroy` | Destroy chosen machines as one job: `{"machines": [{"id", "vmid", "launch"}]}`, the values from `/admin/vms`; 409 with the present list if one is gone |
| POST | `/admin/bulk-extend` | Extend chosen machines: the same body as `/admin/bulk-destroy` |
| POST | `/admin/test-alerts` | Send test alert notifications |
| GET | `/admin/deploy-order` | Use, state and recent events of each `deploy_order` (`?days=` 1-90) |
| POST | `/admin/unsettled/<deployment_id>/clear` | Staff say that an unsettled launch left no machine |
| GET, POST | `/admin/groups` | List student groups; create one (`name` slug, `display_name`, optional VLAN pair) |
| GET, PUT, DELETE | `/admin/groups/<id>` | Read, update or delete a group |
| GET, POST | `/admin/groups/<id>/members` | List a group's members; add one |
| DELETE | `/admin/groups/<id>/members/<user_id>` | Remove a member |
| POST | `/admin/groups/yaml/preview`, `/admin/groups/yaml/apply` | Preview, then apply, a groups YAML file (`plan_token` ties the apply to the previewed file) |

### King of the Hill

The full table, with request bodies, is in [docs/KING_OF_THE_HILL.md](docs/KING_OF_THE_HILL.md#api-summary).

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/koth` | Player map and scoreboard page (session) |
| GET | `/koth/api/state`, `/koth/api/my-team`, `/koth/api/stream` | Player state, own team and token, Server-Sent Events stream |
| POST | `/koth/api/flags/submit` | Submit a flag (session; team comes from group membership) |
| GET | `/admin/koth` | Admin page (admin) |
| POST | `/koth/api/games` | Create a draft game (admin) |
| PATCH, DELETE | `/koth/api/games/<id>` | Edit settings (including `claim_mode`, `claim_port`) or delete a game (admin) |
| POST | `/koth/api/games/<id>/deploy`, `/redeploy`, `/end`, `/cleanup-vms`, `/refresh-ips`, `/force-reset` | Game lifecycle and recovery (admin) |

---

**Describes:** `main`. The latest release is the newest `vX.Y.Z` tag; `CHANGELOG.md` says what `main` has added since.

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
