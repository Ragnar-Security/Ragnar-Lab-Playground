# Development Guide

This guide covers local development of the portal. Repository rules, the
change workflow and the test commands are in
[CONTRIBUTING.md](../CONTRIBUTING.md); where code lives is in the README's
"Project Structure" and in [DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md).

> **Testing against a real Proxmox cluster that others use?** Follow
> [LOCAL_TEST_INSTANCE.md](LOCAL_TEST_INSTANCE.md) instead. The plain development stack runs the
> orphan reaper, which would treat everyone else's VMs as orphans.

## Development setup

Prerequisites: Docker with the Compose v2 plugin, Python 3.12 and
[`uv`](https://docs.astral.sh/uv/) for running the tests, and Git. A Proxmox
cluster is needed only to create real VMs; the unit suite mocks it.

```bash
git clone git@github.com:Ragnar-Security/Ragnar-Lab-Playground.git
cd Ragnar-Lab-Playground

cp .env.example .env              # set PROXMOX_HOST, PROXMOX_PASSWORD, SECRET_KEY, ADMIN_PASSWORD
cp templates.example.yaml templates.yaml   # then replace the example VMIDs

docker compose up -d --build
docker compose logs -f vm-automation

# The dev stack publishes the app on 127.0.0.1:5001 (container port 5000)
curl http://localhost:5001/auth/health
```

`FLASK_ENV` decides how strict the checks are: `development` and `testing`
relax the production secret rules, anything else is production
(`app/config.py`, `is_production()`).

## Looking at the pages: the preview

The preview is the portal with pretend providers, for work on the pages and for
showing them. It needs no settings, database or lab server, reaches nothing
outside your computer. Its data is new at every start, in a temporary folder
`portal-preview-*` that it removes when it ends; a preview that is killed leaves
the folder behind.

```bash
docker compose -f docker-compose.preview.yml up --build   # from Windows too
uv run python -m tests.preview.app                        # Linux or WSL
```

Open http://localhost:5098 and sign in as `staff`, `student` (labs in many
states), `player` (in the same team as `student`, for a second browser) or
`newcomer` (no labs yet, may launch); the password is the login.
Launch and destroy run there with steps that take seconds. The lab "Faulty
Server" always fails, and "Silent Server" is "not confirmed" at first and is
settled after some minutes.

A game of King of the Hill starts with the preview and lasts two hours; two rival
teams take hosts, and the portal checks and scores them as in a real game. Sign in
as `student` or `player`, open **koth** and then **Pretend hosts** to claim hosts
with your token, stop services and find flags. `staff` can hide hosts and scores,
end the game and start another one on `/admin/koth`.

`/components` shows every part of the interface, `/preview/cases` lists states
that are hard to reach, and `?case=<name>` in a page's address shows one. After
a change to Python code, restart it.

`tests/preview/check_pages.py` opens each page at every width in a browser and
reports what a person would trip over (sideways scrolling, small targets, low
contrast, lost focus, console errors). It needs Playwright's Chromium
(`uv run playwright install chromium`). How to add a page and what it is built
from: [FRONTEND.md](FRONTEND.md).

## Development vs production

| Aspect | Development | Production |
|--------|------------|------------|
| **Dockerfile** | `Dockerfile` | `Dockerfile.prod` |
| **Compose file** | `docker-compose.yml` (app published on `127.0.0.1:5001`) | `docker-compose.prod.yml` (app behind Caddy on 80/443) |
| **Entry point** | `run.py` (Flask server, `threaded=True`) | `run_prod.py` under Gunicorn (one gevent worker) |
| **Code changes** | Image is built from the checkout; rebuild or mount the code (below) | Image built from the checkout, or a release image |
| **Env file** | `.env` | `.env` with production values, checked by `scripts/preflight_env.py` |
| **Database** | `mysql-db` with credentials written in the compose file | `mysql-db-prod` with credentials from `.env` |
| **Running user** | root | `appuser` (uid 1000) |
| **Health check** | none | `/auth/health`, enabled |
| **Limits** | none | `nofile` 65536 |

## Running the stack

```bash
docker compose up -d --build          # start (rebuild after dependency changes)
docker compose logs -f vm-automation  # follow the app
docker compose restart vm-automation  # restart after a code change when the code is mounted
docker compose down                   # stop
docker compose down -v                # stop and delete the database volume
```

To see code changes without a rebuild, bind-mount the code in a local
override and restart. `run.py` starts Flask without the reloader, so a change
needs a restart:

```yaml
# docker-compose.override.yml (untracked)
services:
  vm-automation:
    volumes:
      - ./app:/app/app
      - ./templates:/app/templates
      - ./static:/app/static
```

Without Docker: `pip install -r requirements.txt` (or `uv sync`), export
`.env`, point `DATABASE_URL` at a MySQL, run `python scripts/init_db.py`, then
`python run.py`; it serves on port 5000.

## Tests

```bash
uv run python -m pytest tests/ --ignore=tests/integration -q -n auto   # unit suite, all cores
uv run python -m pytest tests/test_<x>.py -q                      # one file
```

The integration suite (Playwright against `docker-compose.test.yml`) and the
opt-in live suites are described in the README ("Testing"),
`tests/integration/README.md` and `tests/live/README.md`. CONTRIBUTING.md
explains why the commands go through `uv run`.

## Exercising the API

The routes are listed in the README's "API Reference". The create call takes
form data, not JSON, and needs a logged-in session:

```bash
# Log in and keep the session cookie
curl -c jar -X POST http://localhost:5001/auth/login \
  -F "login_id=<login>" -F "password=<password>"

# The labs this user may launch, then launch one
curl -b jar http://localhost:5001/templates
curl -b jar -X POST http://localhost:5001/create -F "deployment_group=<display_name>"

# The job that does the work, then the running labs
curl -b jar http://localhost:5001/api/jobs
curl -b jar http://localhost:5001/api/labs

# Change one launch, by its key from /api/labs
curl -b jar -X POST http://localhost:5001/extend  -F "launch=<key>"
curl -b jar -X POST http://localhost:5001/destroy -F "launch=<key>"
```

`/create`, `/destroy` and `/admin/bulk-destroy` answer 202 with a job while it
runs (200 once it has ended); `/api/jobs` shows how it goes. Right after a start
of the portal, requests that change a lab answer 503 until it knows what the last
process was working on.

An admin deploying a group-mode lab also says who it is for: `group_slug=<slug>`
for a student group, or `deploy_for=me` for a copy on their own networks. A
request with neither, or with both, is refused.

## Database access

```bash
docker exec -it mysql-db mysql -u vmuser -pvmpassword vmdatabase

SELECT login_id, is_admin, entry_vlan_tag, internal_vlan_tag FROM users;
SELECT vm_name, template_name, node, expires_at FROM vm_records WHERE destroyed = 0;
```

## Testing expiry

A deployment group's lifetime is its `uptime_minutes` in `templates.yaml`; use
a short value in a test-only catalog (`templates.local.example.yaml`). The
expiry loop runs every minute; follow it with
`docker compose logs -f vm-automation | grep -i expir`.

## Debugging

```bash
docker compose logs --tail=50 vm-automation     # recent output
docker compose logs vm-automation 2>&1 | grep -i error
docker exec -it proxmox-vm-automation python    # a shell with the app importable
```

Test the Proxmox connection from that shell:

```python
from app.proxmox_service import get_proxmox_connection
print(get_proxmox_connection().nodes.get())
```

### Common issues

- **Port in use**: the dev stack publishes `127.0.0.1:5001` and MySQL
  `127.0.0.1:3306`; change the left-hand side of the port in a Compose
  override, there is no port variable in `.env`.
- **The app exits with a configuration error**: an invalid `.env` value or
  `templates.yaml` stops startup with the reason in the log
  (`validate_config()`); it is not retried like a database that is not ready.
- **Database not ready**: wait; `scripts/init_db.py` retries for 30 seconds.

## Making changes

- **A new endpoint**: add it to the matching module under `app/routes/` (one
  blueprint per module, aggregated in `app/routes/__init__.py`), protect it
  with `@login_required` and, for admin routes, `@admin_required`
  (`app/auth.py`).
- **A database column or table**: add it to `app/models.py` **and** an
  idempotent `scripts/migrate_<topic>.py` (check `information_schema` before
  altering): `db.create_all()` never alters an existing table.
- **A setting**: read it in `app/config.py`, add it to `.env.example`, pass it
  in `docker-compose.prod.yml` (and `docker-compose.yml` when development needs
  it), and to `scripts/preflight_env.py` when production has a rule for it.
- **Pages and styles**: `templates/` and `static/`; see
  [FRONTEND.md](FRONTEND.md).
- **A VM backend**: see "VM Backends" in [DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md).

Never hard-code a deployment's values in a tracked file (repository rule 13).

## Additional resources

- [DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md): module map and code flow
- [CONTRIBUTING.md](../CONTRIBUTING.md): rules and workflow
- [LOCAL_TEST_INSTANCE.md](LOCAL_TEST_INSTANCE.md): a throwaway portal against a real cluster
- [PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md): production
