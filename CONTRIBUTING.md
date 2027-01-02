# Contributing

A Flask + SQLAlchemy + MySQL portal that orchestrates lab VM lifecycles on
Proxmox and, optionally, Amazon EC2 and Google Compute Engine
(`ENABLED_BACKENDS`, default `proxmox`). Students log in from an imported
allowlist, pick a template, get VMs created + tracked + auto-expired.
Group-mode and the King-of-the-Hill (KOTH, Proxmox-only) competitive arena
layer on top. Every lifecycle path goes through `app/backends/` (one
`VMBackend` per provider) and dispatches by the record's `backend` column.

This file holds the repository rules other files cite by number ("rule 8",
"rule 13"), the conventions the code relies on, and the commands to test and
run it. Read it before touching the code.

## Workflow — change → test → review → commit

For any **non-trivial change** (anything touching business logic, security
boundaries, the DB schema, or the production deployment), follow this loop
in order. Don't skip steps and don't reorder them.

1. **Make the changes.**
2. **Run the tests.** `uv run python -m pytest tests/ --ignore=tests/integration`
   or the targeted subset for what you touched. Must be green before moving
   on.
3. **Get a review.** Give the reviewer a focused summary of the change and
   the key code paths, and ask for findings ranked Critical / Important /
   Minor with file:line references. **Fix every Critical and Important
   finding** before moving on, then re-run the tests.
4. **Commit.** One descriptive commit per change.

**Why this matters.** A change once shipped six important issues that the
whole unit suite passed cleanly (a race in claim-event ordering, an
unbounded base64 decode, missing PATCH bounds, NaN/Inf points, a YAML-bomb
gap, a race window in flag dedup). Review found all of them. Tests verify
code correctness; review catches design and threat-model gaps the tests
can't see.

**Trivial exceptions.** A single-line typo fix, a docstring tweak or a
README edit can skip the review. Anything else gets one.

## Test, build, and deploy commands

| Action | Command |
|--------|---------|
| Unit tests (full) | `uv run python -m pytest tests/ --ignore=tests/integration -q -n auto` (one process per core; drop `-n auto` to run serially) |
| Unit tests (focused) | `uv run python -m pytest tests/test_<x>.py -q` |
| Local dev stack | `docker compose up -d` (uses `docker-compose.yml`) |
| Local prod-parity stack | `docker compose -f docker-compose.prod.yml up -d --build` |
| Apply a migration | `docker compose -f docker-compose.prod.yml exec vm-automation python scripts/migrate_<name>.py` (all idempotent) |
| Tail prod logs | `docker compose -f docker-compose.prod.yml logs -f vm-automation` |

The full unit suite needs Linux, WSL or a Linux container: the application
imports `fcntl` and `termios`. On native Windows, a handful of files pass
from a real Git checkout (they read the index, so an extracted archive will
not do):

```bash
uv run python -m pytest -q \
  "tests/test_audit_vlan_pairs.py" "tests/test_headscale_policy.py" \
  "tests/test_public_repository.py" \
  "tests/test_ci_change_classifier.py" "tests/test_ci_test_accounting.py" \
  "tests/test_script_modes.py::test_every_directly_run_script_is_committed_executable" \
  "tests/test_script_modes.py::test_the_pair_audit_entry_points_are_committed_executable"
```

Use **Merge when ready** to put your PR in the merge queue. The queue tests
your PR on top of `main` and the PRs ahead of it. If your PR has a merge
conflict, it leaves the queue and you need to update it by hand. GitHub
refuses to merge into `main` while a review comment on the pull request is
unresolved.

CI starts on every pull request to `main`, every merge queue check request,
and every push to `main` or `features/*`. When every changed file is prose,
it runs only the unit tests that read documentation and skips the integration
suite; both required checks still report. Prose means Markdown files anywhere
and `.md`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.svg` or `.txt` files under
`docs/`. This includes `CHANGELOG.md` and Markdown runbooks, even when they
ship in the release bundle. A change to any non-prose file runs the full suite, and
so does any doubt: a tag, a release or manual run, a new branch or a force
push, an empty diff, an unexpected checkout or a git error. The rules live in
`classify_changes.py` under `.github/scripts/`.

The documentation path selects top-level `tests/test_*.py` files whose
text mentions `.md`, `docs/`, `README` or `CHANGELOG`.
`test_documentation_path_covers_all_unit_documentation_tests` checks that
the selection covers all matching unit tests;
`test_integration_tier_has_no_documentation_tests` checks that no integration
test matches.

Every collected test belongs to exactly one CI tier, and a skip or expected
failure that is not on the allowlist fails its tier: both live in
`tests/accounting.toml` (see `tests/README.md`, "Tiers and skips in CI").
CI cancels a pull request's older run when a new push arrives. Merge queue
runs, pushes, release calls and tags each get their own concurrency group.
The release workflow has its own group.

Do **not** run `pytest` directly — always go through `uv run` so the
managed venv is used.

## Production architecture

The production stack is defined by `docker-compose.prod.yml`; each operator
supplies the deployment's hostnames, credentials, and infrastructure values:

- **caddy** (`caddy:2-alpine`) — reverse proxy, TLS via Let's Encrypt,
  serving the hostname from `SITE_DOMAIN`. **HTTP/3 is intentionally
  disabled** (`servers { protocols h1 h2 }` in `Caddyfile`) — H3
  cancellations generated 502s under classroom load. Re-enable only after
  validating QUIC stability at scale.
- **vm-automation** (built from `Dockerfile.prod`) — Flask app under
  gunicorn. **Single worker, gevent class.** This is by design:
  APScheduler (scoring tick) and the SSE event bus (KOTH live
  scoreboard) are in-process; a second worker would mean a second
  scheduler racing the first and SSE events fanning out to the wrong
  subscriber set. Concurrency comes from greenlets, not threads.
  Configured in `gunicorn.conf.py`.
- **db** (`mysql:8.0`) — `--max-connections=300` so the SQLAlchemy pool
  (50 + 100 overflow), the 3 connections of the job writer, and migrations and
  backups don't hit the cap.
- **ulimits**: `nofile: 65536` on `vm-automation` (Docker default of 1024
  was the EMFILE crash root cause).

### Things that will bite you if you change them

1. **Don't bump `workers` above 1 in `gunicorn.conf.py`.** It will silently
   break SSE delivery and double-tick the scheduler. If you genuinely need
   multi-worker scaling, you need Redis pub/sub for the event bus and an
   out-of-process scheduler first.
2. **Don't switch `worker_class` back to `gthread` or `sync`.** SSE clients
   become OS threads instead of greenlets and the FD/memory budget falls
   apart at ~30 concurrent tabs.
3. **`run_prod.py` calls `gevent.monkey.patch_all()` at the very top** —
   before `import threading`, before `import sys` is even fully resolved.
   Don't move imports above it.
4. **Gunicorn `worker_int` / `worker_abort` / `worker_exit` hooks** all
   call `koth_scorer.stop_scheduler()`. This is the only thing standing
   between a graceful restart and minutes of `cannot schedule new futures
   after shutdown` log spam. If you add a hook, keep this call in it.
5. **Caddy uses `dynamic a` upstream resolution + active health checks.**
   When you redeploy `vm-automation`, the new container gets a fresh
   docker-network IP — Caddy re-resolves within ~10 s and probes
   `/auth/health` every 5 s. Don't switch to a static `vm-automation:5000`
   upstream or you'll go back to "no upstreams available" 503s on every
   redeploy.
6. **APScheduler is in-process.** `app/koth_scorer.py:start_scheduler` is
   guarded by a process-wide flag. Don't try to call it from outside the
   primary worker — `run_prod.py` uses `fcntl.flock` on
   `/tmp/vm_automation_primary_worker.lock` to ensure only one worker
   spins it up.
7. **A purge of the roster tables does not change the roster.**
   `scripts/init_db.py` re-seeds `student_whitelist` from
   `data/students_merged.csv` on EVERY container start, not only the first.
   `import_student_whitelist()` re-imports whenever the whitelist holds no
   real students. A purge therefore undoes itself on the next restart. This
   has happened: the previous term's students came straight back, and the
   SQL had reported success. **Replace the CSV first, then
   purge, then restart.** `scripts/term_changeover.sh` enforces that order.
8. **`data/students_merged.csv` holds live VPN credentials and is never
   committed.** It carries one reusable headscale pre-auth key per student
   plus SIS IDs and emails, which are FERPA-protected education records.
   Production reads it from the untracked `data/` directory of its checkout;
   `scripts/term_changeover.sh` delivers it over SSH. `.gitignore` excludes
   it, and every other CSV in `data/`. Never `git add -f` a roster, a Canvas
   export, or a key file: student data and credentials never go in git.
9. **The test student is gated behind `SEED_TEST_STUDENT=1`.** Only
   `docker-compose.test.yml` sets it, because the integration suite signs in
   as `teststudent` with a known password. Production must never seed that
   account. `create_test_student()` refuses to run without the variable.
10. **Admission, VMID allocation, VM lifecycle locks and the password-reset
    limiter are shared through the database; the scheduler and SSE bus are
    not.** `app/coordination.py` keeps node-memory reservations, VMID
    reservations plus the VMID high-water mark, and reset-failure stamps in
    tables. Each check-and-reserve runs in one transaction that locks a
    `coordination_state` row (`SELECT ... FOR UPDATE`). `vm_lifecycle_lock`
    is a process lock; with `DISTRIBUTED_VM_LOCKS=true` (required before a
    second worker; default false) it also holds MySQL
    `GET_LOCK('vm-lifecycle-<database>-<vmid>')` on a dedicated connection,
    falling back to the process lock during a database outage so cleanup
    can still remove guests. Re-entering a held VMID raises RuntimeError.
    That does not make a second worker safe. This state still lives in one
    process, so `workers` stays 1 (rule 1): APScheduler (rule 6); the SSE
    event bus fan-out; the launch and destroy jobs (`app/lab_jobs.py`: the
    threads that carry them out, their steps in memory, and the supervisor
    that takes over after a restart); the deploy locks and the VM names being
    deployed (`_acquire_deploy_lock`, `_claim_vm_names`; `/create`, `/extend`, group
    changes and KOTH game creation try them and answer 409, never wait, so
    holding one while waiting for a VMID lock or a `coordination_state` row
    cannot deadlock);
    the orphan reaper's sweep schedule; the
    `note_vm_state` sighting counters that reconcile and `/api/labs` use to
    confirm a guest missing; and alert outbox delivery, which reads pending
    rows without claiming them, so every worker's expiry loop would send
    each alert. The untracked-survivors file is safe across processes
    (`fcntl.flock` on sidecar lock files). Leases use `time.time()` epoch
    seconds, not local DateTimes.
    Node memory is `memory.available` (MemAvailable), never
    `memory.free`: ZFS ARC and page cache can leave MemFree low even when
    reclaimable memory is available. See `docs/LOAD_BALANCING.md`.
11. **Logout revokes through `User.session_version`.** Sessions are signed
    cookies, so clearing one never revoked its copies. Authorize through
    `get_authenticated_user()` / `login_required`; never trust
    `session['user_id']` directly.
12. **The orphan reaper destroys Proxmox guests and cloud resources.**
    `app/orphan_reaper.py` removes expired `student-`/`group-` guests that
    have no VMRecord. Keep the app naming and the `Expires:` line in clone
    descriptions stable, or it stops recognising (safe) or misjudges
    (unsafe) guests. Its cloud pass lists only resources carrying this
    portal's `LAB_SITE_ID` tag/label (GCP networks: the exact
    `lp-<site>-s-<slot>` / `lp-<site>-d-<key>` names) and deletes only on
    positive evidence that nothing owns one: no live record, no create
    reservation or admission, and expiry (instances) or creation time
    (networks) older than `ORPHAN_REAPER_GRACE_MINUTES`. Any unknown
    (missing tag or timestamp, failed inventory) keeps the resource, and
    every delete re-reads its identity first. Never widen inventory beyond
    the site tag, and never treat a failed listing as an empty one.
    Routers (`lab-playground-kind=router`) are never listed.
    `ORPHAN_REAPER_DRY_RUN=true` logs decisions only. A sweep runs after
    the expiry pass and stops starting guests or cloud resources past
    `ORPHAN_REAPER_MAX_PASS_SECONDS` / `_GUESTS` (one budget for the Proxmox
    and cloud passes), so it cannot starve expiry.
    Alert outbox delivery follows the same rule: it runs after expiry and
    reconcile, and stops starting alerts past
    `ALERT_DISPATCH_MAX_PASS_SECONDS` / `_ALERTS`.
13. **Site-specific identities and infrastructure never belong in tracked
    files.** Real hosts, domains, usernames, node/storage names, VMIDs,
    cloud account/project/VPC/image/router ids, and credentials live only in
    operator-owned `.env`, `templates.yaml`, `scripts/site.env`,
    `config/headscale-acl.json`, `docker-compose.cloud.yml` and
    `data/students_merged.csv`. Commit only their neutral example files.
14. **Cloud SDKs must stay gevent-safe.** AWS uses `boto3` (urllib3); GCP
    uses the Compute REST API through `google.auth`'s `AuthorizedSession`
    (`requests`). Never add a gRPC-based Google client library: grpcio is
    not gevent-safe under `monkey.patch_all()`. Backends read settings as
    `config.<NAME>` at call time via `importlib.import_module('app.config')`;
    `from app import config` yields the config-class mapping, not the module.
    Credentials come only from boto3's chain and Application Default
    Credentials, never from a tracked file. `docs/CLOUD_BACKENDS.md` is the
    operator runbook.
15. **One-shot tools run beside the live server.** `create_app()` starts no
    background work: no scorer, no job supervisor, no expiry loop. `run.py` and
    `run_prod.py` start it. Keep it that way, so that a one-shot tool never
    becomes a second server.

16. **A job is a display, never proof.** What may exist at a provider is known
    from `LaunchClaim` and `VMRecord`, and how a job ended is read from them,
    never from its last step. Nothing of a job thread may wait on a request's
    database session, and a request that changes a lab is refused with 503
    (`lab_change`) until the last process's jobs are known. Put that decorator
    on every new such route.

### Changing the roster between semesters

Use one command. The dry run is the default and writes nothing:

```bash
scripts/term_changeover.sh <canvas-export>.csv            # report only
scripts/term_changeover.sh --apply <canvas-export>.csv    # back up, then change
```

It covers all three stages: the headscale users and keys, the mounted roster
file, and the production database. A second run of a finished changeover
reports "nothing to do" at every stage. `docs/TERM_CHANGEOVER.md` carries the
procedure, the rollback and the four failure modes behind these rules.

Rotating keys without a roster change is `scripts/rotate_headscale_keys.sh`
(dry run by default). It must update the database as well as the CSV, and
expires old keys only after the database update succeeds.


### Capacity planning

Do not copy sizing claims from an old deployment. Measure the operator's
target host under the expected class load.

The KOTH client rework substantially reduced browser-driven load. Every open
tab previously answered each `scan` event by re-fetching `/koth/api/state`.
The `scan` event now carries complete state and the client renders from it, so
a classroom costs roughly one bootstrap request per tab plus one serialized
frame per tick.

`/koth/api/_diag` (admin-only) exists — subscriber count,
dropped frames, tick duration + overrun count, boxes in guest-agent
backoff, DB pool checkouts. Read it *during* a game.

**Worker recycling is off** (`max_requests = 0`). This process owns the
APScheduler tick and the in-memory SSE bus, so a recycle drops every open
scoreboard and restarts scoring mid-game; at the old 5 req/s that fired
every ~17 minutes of play. If memory grows, fix the growth — do not
re-enable recycling.

## Repo layout (orienting)

```
app/                        # Flask app (blueprints, models, helpers)
  routes/                   # one module per blueprint
    koth.py / koth_admin.py / koth_player.py
  koth_scorer.py            # APScheduler tick: claim capture, probe, score
  koth_events.py            # SSE pub/sub — one serialization per publish
  koth_scoring.py           # pure scoring math
  koth_scanner.py           # TCP service probe + claim-beacon read
  concurrency.py            # bounded fan-out (gevent pool or threads)
  backends/                 # VMBackend registry + proxmox/aws/gcp adapters,
                            # network slots, cloud admission and names
  vm_provisioning.py        # admit -> router -> slot network -> create; retire cleanup
  deploy_order.py           # deploy_order in templates.yaml: tiers, thresholds, which labs fit
  launch_claims.py          # launches whose outcome is not known; they hold their place in the cap
  backend_health.py         # is a backend up, down or refusing; shared by all workers
  deploy_order_log.py       # skipped tiers and stopped deployments, for staff
  deploy_order_view.py      # the data of "Where labs run" on the settings page
  lab_jobs.py / lab_destroy.py  # launches and destroys that run as jobs
  lab_view.py / lab_job_view.py # what the pages show of labs and jobs, and who sees it
  lab_terminal.py           # the text about each lab; lines are added and never changed
  lab_start.py / lab_topology.py / lab_places.py  # login commands, networks and places
  page_context.py           # the list of pages, navigation and status bar
  orphan_reaper.py          # Proxmox + cloud leftover sweep
  tasks.py                  # expiry loop: destroy, reconcile, reap, stop idle cloud routers
  template_manager.py       # templates.yaml accessors and validate_template_config()
  vlan_allocator.py         # student/group/KOTH VLAN pairs from VLAN_BANDS; the recorded layout
  network_protection.py     # protected group/KOTH internal VLANs (set by apply_headscale_policy.sh)
  coordination.py           # admission, VMID and reset-limiter state shared through the database
  alert_outbox.py           # transactional outbox for operator alerts
  models.py                 # SQLAlchemy models
  config.py                 # env-var-driven config + KOTH defaults
  __init__.py               # create_app() factory; starts no background work
docs/                       # guides and runbooks (docs/README.md is the index)
  KING_OF_THE_HILL.md       # KOTH user/admin guide
  PRODUCTION_DEPLOYMENT.md  # deploy guide (read this before changing prod stack)
  CLOUD_BACKENDS.md         # AWS/GCP operator runbook
  JUMPBOX.md, STAGING.md    # the Proxmox lab router; the permanent staging stack
  INTERNAL_VLAN_ROLLOUT.md  # upgrade to per-student internal VLANs and group/KOTH isolation
  TERM_CHANGEOVER.md        # roster changeover across Headscale, files and database
  RELEASING.md              # cutting a vX.Y.Z release
scripts/                    # idempotent migration scripts (migrate_*.py) + ops tools
  site.env.example          # workstation operations settings (copy to scripts/site.env)
  jumpbox_*.sh/.py          # build and configure the lab jumpbox (docs/JUMPBOX.md)
  term_changeover.sh        # roster changeover (docs/TERM_CHANGEOVER.md)
  accept_vlan_layout.py, audit_vlan_pairs.py  # VLAN_BANDS layout record and pair audit
  export_network_slots.py   # roster/VLAN/backend export
  headscale_policy.py       # renders the per-student Headscale policy
  apply_headscale_policy.sh # export -> render -> diff -> apply (dry run by default)
static/                     # css/, js/ (core/, views/, pages/), fonts/; see docs/FRONTEND.md
templates/                  # Jinja templates: layout/, partials/, macros/, pages/
templates.example.yaml       # Example VM template + deployment-group catalog
gunicorn.conf.py            # production worker config — do not bump workers
run_prod.py                 # gunicorn entry point — monkey.patch_all() first line
docker-compose.prod.yml     # production stack
Caddyfile                   # reverse proxy config
tests/                      # unit tests; tests/integration: Playwright against a fake Proxmox host
  preview/                  # the portal with pretend data, and check_pages.py
  backends/                 # one contract suite for every backend + AWS/GCP in-memory fakes
  live/                     # opt-in real Proxmox/AWS/GCP runs (LIVE_PROXMOX/LIVE_AWS/LIVE_GCP=1)
```

## Conventions

- **Models**: `created_at` / `updated_at` defaults via `datetime.now()`
  (NOT `utcnow()`). Mixing the two created cooldown bugs in non-UTC tz —
  and again when `koth_games.started_at` was written with
  `utcnow()` while the scoring tick compared `ends_at` against `now()`,
  so time-boxed games auto-ended a whole tz offset late and left every VM
  running. Columns are naive LOCAL, everywhere, no exceptions.
  When emitting a timestamp to the browser, serialize it through
  `models._iso_local()` so it carries the host's real UTC offset.
  **Do not append a bare `Z`** — that was the old rule, it asserts UTC
  about a value that is local, and it masked the bug above by making the
  countdown look right while the server-side gate was wrong.
  The coordination tables' `expires_at` / `failed_at` are not DateTimes:
  they are `time.time()` epoch seconds in DOUBLE columns, compared across
  workers and never shown to anyone.
- **Migrations** must be idempotent (check `information_schema` before
  altering). Filename pattern: `scripts/migrate_<topic>.py`.
- **`templates.yaml`** is operator-owned, untracked, and bind-mounted
  read-only into prod. Editing it on the host + restarting the container
  picks up changes — no rebuild. `TEMPLATES_FILE` selects an alternate path.
- **Tests**: prefer `app.test_client()` (no real sockets). When mocking
  Proxmox API calls, mock at `proxmoxer.ProxmoxAPI` boundary.
- **Pages**: build HTML only with `html` from `static/js/core/dom.js`, keep
  views free of `document` and `fetch`, and write no inline style or script
  (`docs/FRONTEND.md`).
- **Comments**: write WHY, not WHAT. Past-incident references are valuable
  ("we tripped this once; here's what to avoid"). Don't add
  end-of-file change-log style comments.
- **Never delete a `VMRecord` because a Proxmox call failed.** The expiry
  daemon tracks VMs by database row, so a deleted row means the VM runs
  until a human notices. `_verify_vm_exists` returns
  `present | missing | config_error | unknown`, and only `missing` —
  confirmed by the cluster inventory not listing the vmid, from a ≤1s-old
  snapshot taken with `allow_stale=False` — may trigger cleanup. A deleted
  VM and a corrupted config give the *same* HTTP 500 "does not exist", so
  the config endpoint alone can never answer this question.
  The expiry loop's `reconcile_missing_vm_records` retires a live record
  only after that answer held for `ORPHAN_CONFIRM_SECONDS`, the last read
  under `vm_lifecycle_lock`; any other answer restarts the count.

## Where to find more

- `docs/KING_OF_THE_HILL.md` — KOTH user-facing guide
- `docs/FRONTEND.md` — styles, components and how to add a page
- `docs/PRODUCTION_DEPLOYMENT.md` — full prod deploy + rollback playbook
- `docs/CLOUD_BACKENDS.md` — AWS/GCP setup, IAM, cost, Headscale policy,
  jumpbox VLAN isolation, teardown and rollback
- `docs/JUMPBOX.md` — the Proxmox lab router
- `docs/STAGING.md` — the permanent staging stack; its acceptance test gates changes to the lab network
- `docs/INTERNAL_VLAN_ROLLOUT.md`, `docs/TERM_CHANGEOVER.md` — the upgrade and roster runbooks
- `docs/RELEASING.md` — versions and tags (`main` can be ahead of the latest tag)
- `docs/README.md` — index of every doc
