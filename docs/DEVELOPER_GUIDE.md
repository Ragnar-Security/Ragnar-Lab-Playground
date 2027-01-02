# Developer Quick Start Guide

## Getting Started

### First Time Setup

> **Shared Proxmox cluster?** A fresh portal's orphan reaper is on by default, reads every guest in the
> cluster and deletes app-named guests past their `Expires:` line that have no record in *its own*
> database, which includes guests another portal still tracks. Do not point a new database at a
> cluster other people use with these steps; follow
> [LOCAL_TEST_INSTANCE.md](LOCAL_TEST_INSTANCE.md) (reaper off first, test logins, test network).

```bash
# Clone or enter the project directory
cd /path/to/Ragnar-Lab-Playground

# Install dependencies (using uv)
uv pip install -r requirements.txt

# Copy environment template
cp .env.example .env

# Edit .env with your Proxmox credentials, then create the catalog
nano .env
cp templates.example.yaml templates.yaml
```

### Running the Application

```bash
# Start with uv
uv run python3 run.py

# Or with Docker (the dev stack serves http://localhost:5001)
docker compose up -d

# View logs
docker compose logs -f vm-automation

# Stop Docker container
docker compose down
```

## Project Structure at a Glance

```
Ragnar-Lab-Playground/
├── app/                 ← Application package
│   ├── __init__.py      ← App factory (create_app)
│   ├── backends/        ← VMBackend contract + proxmox/aws/gcp adapters
│   ├── vm_provisioning.py ← Backend-generic create/destroy sequence
│   ├── lab_jobs.py      ← Launches and destroys that run after the answer
│   ├── lab_destroy.py   ← The work of a destroy job
│   ├── lab_view.py      ← The running labs, as the pages show them
│   ├── lab_job_view.py  ← Which jobs a person sees, and in which words
│   ├── lab_terminal.py  ← The text about each lab, to which lines are only added
│   ├── launch_claims.py ← Launches whose outcome is not settled
│   ├── config.py        ← Settings & env variables
│   ├── models.py        ← Database schema
│   ├── proxmox_service.py ← Proxmox API wrapper
│   ├── template_manager.py ← Catalog loading
│   ├── page_context.py  ← The list of pages, navigation and status bar
│   ├── routes/          ← Web endpoints, one module per blueprint
│   └── tasks.py         ← Background jobs
├── templates/           ← HTML: layout/, partials/, macros/, pages/
├── static/              ← css/, js/ (core/, views/, pages/), fonts/
├── tests/               ← Unit tests; preview/ is the portal with pretend data
├── scripts/             ← Migrations, init_db.py, operations tools
├── data/                ← Runtime data (untracked)
├── run.py               ← Dev entry point (run_prod.py under Gunicorn)
├── templates.yaml       ← Your lab catalog (untracked; copy of templates.example.yaml)
└── requirements.txt     ← Python dependencies (generated from uv.lock)
```

## Commonly Needed Tasks

### ❓ "Where do I add a new web endpoint?"
→ **app/routes/<module>.py**, in the blueprint of the matching module
(`app/routes/__init__.py` aggregates them). Protect it with `@login_required`,
and `@admin_required` for admin routes (`app/auth.py`).
```python
@vm_status_bp.route('/my-endpoint', methods=['GET'])
@login_required
def my_endpoint():
    """Endpoint documentation"""
    return jsonify({'result': 'data'})
```

### ❓ "How do I track a new VM property?"
→ **app/models.py** (add the column) **and** a `scripts/migrate_<topic>.py`
(`db.create_all()` never alters an existing table):
```python
new_field = db.Column(db.String(255))
```

### ❓ "I need to call a new Proxmox API"
→ **app/proxmox_service.py** (add function)
```python
def new_api_call(proxmox, node, vmid):
    """New API call"""
    return proxmox.nodes(node).qemu(vmid).new_endpoint.get()
```

### ❓ "How do I modify VM creation?"
→ **app/routes/vm_creation.py** - `create_vm()` (the checks and the job), `deploy_bundle()`, `create_single_vm_task()` (provider-neutral)
→ **app/backends/<provider>.py** - `create()` for what one provider does (Proxmox clone: `create_qemu_vm()` / `create_lxc_container()` in `app/routes/vm_creation.py`)

### ❓ "I need to change how templates are loaded"
→ **app/template_manager.py**

### ❓ "Where are configuration values?"
→ **app/config.py** (edit values or .env file)

## Understanding the Code Flow

### Pages

A page is a Jinja template that holds only the frame. Its script asks a JSON
route, which checks access itself, and a view turns the answer into markup.

```
GET /labs  → app/routes/pages.py: render_page()   (app/page_context.py)
        ↓
templates/pages/labs.html  +  static/js/pages/labs.js  (requests and events)
        ↓
static/js/views/labs.js      JSON in, markup out; no document, no fetch
        ↓
static/js/core/              fetch (api.js), escaping (dom.js), tables, dialogs
```

How to add a page, and the classes it can use: [FRONTEND.md](FRONTEND.md).

### Launching a lab

A request only stores a job. The work happens in a thread of the one portal
worker (a greenlet in production), so it goes on when the browser is closed.

```
/launch: static/js/pages/launch.js → POST /create  (a request_key of the page)
        ↓
app/routes/vm_creation.py: create_vm()
  every refusal; deploy lock; VM names; lab_jobs.start() → 202 with the job
        ↓                                        ↑ GET /api/jobs, every 2 s
the job thread: _deploy_on() or _deploy_in_order()   (writes its steps)
        ↓
deploy_bundle() → create_single_vm_task() per machine
  backend_block() picks the machine's proxmox/aws/gcp spec → VMSpec
        ↓
app/vm_provisioning.py: create_vm()
  admit → (cloud) start router → (cloud) ensure slot network → backend.create()
        ↓
app/routes/vm_creation.py: log_vm_to_database()
  VMRecord with backend, provider_id, deployment_id, network_slot, networks
  (the records, the claims they end and the job's recorded_at in one commit)
```

### Destroying a lab

`/destroy` names one launch (`launch`, the key in `GET /api/labs`), so an old
page cannot destroy a newer lab of the same name. The job (`app/lab_destroy.py`)
checks the record, the identity of the machine and the person's right again
before every try. A silent provider is asked again after 5, 15 and 30 seconds;
then the record stays and the job ends `unconfirmed`.

### Jobs and claims

There are three records, with three purposes:

- A **claim** (`launch_claims`) is the obligation: a machine may exist that no
  `VMRecord` knows.
- A **job** (`lab_jobs`, `lab_job_steps`) is the display: its steps and its
  closing sentence.
- A **terminal** (`lab_terminals`, `lab_terminal_lines`) is the text about one
  lab, from its launch to its destroy. Its lines are written in the transaction
  that stores what they tell, and never change afterwards: see
  `app/lab_terminal.py`.

What happened is decided from claims and records, never from steps. After a
restart the supervisor takes over the jobs of the last process: until it has,
routes that change a lab answer 503. Read the module docstring of
`app/lab_jobs.py` before changing either.

### Expiry

```
app/tasks.py: check_and_destroy_expired_vms() (every 60 sec)
        ↓
VMRecord.expires_at has passed
        ↓
backend_for(record).inspect() → vm_provisioning.destroy_vm(ref, STRICT)
        ↓
record retired only when the guest is confirmed gone;
vm_provisioning.after_record_retired() releases unused cloud networks
        ↓
launch claims settled, old jobs forgotten, orphan reaper, idle cloud routers
```

## VM Backends

Every lifecycle path (create, list, extend, destroy, expiry, sweep) talks to a
provider only through `app/backends/`, so routes and tasks hold `VMSpec` /
`VMRef` values and never a provider client:

- **`app/backends/base.py`** — the `VMBackend` protocol (`probe`, `admit_bundle`, `create`,
  `inspect`, `destroy`, `confirm_absent`, `ip_addresses`, `status`,
  `set_expiry`, `list_managed`, `delete_resource`, slot and router hooks) and
  the rules every backend shares, such as never deleting a guest whose
  identity does not match. It imports nothing from the app, so any module may
  import it.
- **`app/backends/__init__.py`** — the registry. `get_backend(name)` refuses a
  backend missing from `ENABLED_BACKENDS`; `backend_for(record)` dispatches by
  `VMRecord.backend`, and a row from before that column existed counts as
  `proxmox`. A record on a disabled backend is therefore kept, never
  destroyed, until the backend is enabled again.
- **`proxmox.py`** adapts the existing `app/proxmox_service.py` functions
  without rewriting them, so the existing patch points still govern its tests.
  Its router and slot hooks are no-ops. **`aws.py`** (boto3) and **`gcp.py`**
  (Compute REST through `google.auth`; never a gRPC client, which is not
  gevent-safe) share `cloud_common.py` (tags and names),
  `cloud_admission.py` (the per-cloud machine cap) and `network_slots.py`
  (slot-to-`/26` arithmetic).
- **`admit_bundle` reserves room for every machine of a deployment or for
  none.** `BundleAdmission` in `app/vm_provisioning.py` renews and releases
  the reservations. What it raises tells `app/routes/vm_creation.py` how to go
  on: `CapacityExhausted` is a full backend, `BackendUnreachable` and
  `InventoryUnavailable` one that is down, and anything else needs an operator.
- **`app/launch_claims.py`** records every launch before it is sent. A cloud
  `create` calls `before_send(request_id)` right before the one request that can
  start a machine, and raises `LaunchRefused` only when the provider's answer
  proves that it started nothing. The Proxmox `create` may try a second VMID, so
  it calls `on_claim(vmid, node)` before each attempt and `on_task(vmid, upid)`
  once Proxmox has accepted it. The expiry pass settles what stayed open. A cloud
  answers `trace_launch` for one launch, Proxmox `trace_launches` for many from one
  inventory. "Found" is only a machine that is provably the launch's;
  `LaunchUnproven` stands for anything else at that VMID. This is the only way a
  machine without a record gets one. Staff close a launch that nobody can prove
  with "Clear" on the Machines page (`launch_claims.clear()`). The cleanup record that it gets makes its
  `VMRef` `exact`, so `inspect()` proves the machine again before every stop and
  delete. `GUEST_MISMATCH` then says that another machine has the VMID, which ends the
  cleanup; `GUEST_UNKNOWN` keeps the record. Never delete a Proxmox machine because of its name.
- **`app/deploy_order.py`** parses `deploy_order` and decides which tiers fit a
  group, **`app/backend_health.py`** decides whether a backend is down and
  alerts once per change, **`app/deploy_order_log.py`** records what was
  skipped, and **`app/deploy_order_view.py`** builds the staff page.
- **`template_spec.py`** resolves which backend a deployment group runs on and
  each machine's spec block.

Adding a backend touches: its name in `KNOWN_BACKENDS` (`base.py`), a lazy
factory in `_DEFAULT_FACTORIES` (`__init__.py`; lazy so importing the package
never imports `app.config`), its required template keys in
`CLOUD_REQUIRED_KEYS` (`template_spec.py`), its settings and startup checks in
`app/config.py`, `.env.example` and `docker-compose.prod.yml`, and a case in
the shared contract suite `tests/backends/test_backend_contract.py`, whose
test bodies never change per backend. Operator-facing behaviour belongs in
`docs/CLOUD_BACKENDS.md`.

## Code Patterns Used

### Database Operations
```python
# Add a record
record = VMRecord(vmid=100, vm_name="test")
db.session.add(record)
db.session.commit()

# Query records
vm = VMRecord.query.filter_by(vmid=100).first()
vms = VMRecord.query.all()

# Update a record
vm.destroyed = True
db.session.commit()
```

### Proxmox API Calls
```python
# Connection
proxmox = get_proxmox_connection()

# LXC operations
proxmox.nodes(node).lxc(vmid).config.get()
proxmox.nodes(node).lxc.create(vmid=100, ...)

# QEMU operations
proxmox.nodes(node).qemu(vmid).config.get()
proxmox.nodes(node).qemu(vmid).status.start.post()
```

### Routes
```python
@vm_status_bp.route('/endpoint', methods=['POST'])
@login_required
def endpoint():
    data = request.form.get('key')
    try:
        # Do something
        return jsonify({'success': True, 'result': value})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})
```

## Common Errors & Solutions

### `ModuleNotFoundError: flask_sqlalchemy`
```bash
uv pip install Flask-SQLAlchemy==3.0.5
```

### `Address already in use` (port 5000)
```bash
# Kill existing process
lsof -ti:5000 | xargs kill -9

# Or use different port in run.py
```

### Database errors
```bash
# Reset the database (deletes the MySQL volume)
docker compose down -v
docker compose up -d
```

### Proxmox connection fails
- Check `app/config.py` values
- Verify `.env` file settings
- Test token authentication: `PROXMOX_TOKEN_ID` and `PROXMOX_TOKEN_SECRET`

## Debugging Tips

### Print debugging
```python
print(f"Debug: {variable_name}")
# Better: use logging (add later)
```

### Check database
```bash
# Connect to the database directly
docker compose exec db sh -c 'mysql -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE" -e "SELECT * FROM vm_records;"'
```

### View logs
```bash
# With uv
uv run python3 run.py  # logs to console

# With Docker
docker-compose logs -f vm-automation
docker-compose logs -f vm-automation --tail 100
```

### Test Proxmox connection
```python
from app.proxmox_service import get_proxmox_connection
proxmox = get_proxmox_connection()
print(proxmox.nodes.get())  # Should list your nodes
```

## Tests

The suite lives in `tests/` (pytest, in-memory SQLite, the Proxmox API mocked;
AWS and GCP adapters run against in-memory fakes in `tests/backends/`).
Run it through `uv`, as CONTRIBUTING.md requires:

```bash
uv run python -m pytest tests/ --ignore=tests/integration -q -n auto
uv run python -m pytest tests/test_<x>.py -q
```

Prefer `app.test_client()` (no real sockets) and the fixtures in
`tests/conftest.py`; mock Proxmox at the `proxmoxer.ProxmoxAPI` boundary. A
new backend is added to the shared contract suite
(`tests/backends/test_backend_contract.py`) rather than given its own
lifecycle tests.

## Useful Commands

```bash
# Check syntax
python3 -m py_compile app/__init__.py app/routes/__init__.py app/models.py

# Run specific module
uv run python3 -c "from app.models import db; print('DB loaded')"

# Show imports
python3 -m modulefinder run.py

# Format code (install black first)
black app/ run.py

# Find all TODOs/FIXMEs
grep -r "TODO\|FIXME" app/
```

## Documentation Files

- **DEVELOPMENT.md** - Local setup, preview, running and debugging
- **FRONTEND.md** - Styles, components and how to add a page
- **DOCKER.md** - Docker deployment guide
- **../README.md** - Project overview, configuration and API reference
- **../CONTRIBUTING.md** - Repository rules and workflow

## Quick Reference: Where to Edit

| Need to... | Edit | Search for |
|-----------|------|-----------|
| Add config option | app/config.py | `PROXMOX_` |
| Add DB column | app/models.py | `class VMRecord` |
| Add Proxmox call | app/proxmox_service.py | `def ` |
| Add or change a VM backend | app/backends/ | `KNOWN_BACKENDS`, `class VMBackend` |
| Add template feature | app/template_manager.py | `def ` |
| Add web endpoint | app/routes/<module>.py | `Blueprint(` |
| Add a page | app/page_context.py, app/routes/pages.py, templates/pages/ | `PAGES` |
| Change what a page shows | static/js/views/ | the view of that page |
| Add background task | app/tasks.py | `def ` |
| Change app startup | run.py | `create_app()` |

## Getting Help

1. Check the relevant module's docstring
2. Look at the matching module under `app/routes/` for a similar endpoint
3. Search for similar code in the codebase
4. Review git history: `git log -p` (if using git)

---

**Happy coding!** The modular structure makes it easy to add features and fix bugs. 🚀
