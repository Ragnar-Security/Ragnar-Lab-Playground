# Test Suite

The unit suite runs without a cluster, a cloud account or a browser. The
repository's rules for running it are in [CONTRIBUTING.md](../CONTRIBUTING.md).

## Running tests

```bash
# Unit suite (what CI runs): one worker process per core, from pytest-xdist
# in the dev group. Drop `-n auto` to run serially, for example under a debugger.
uv run python -m pytest tests/ --ignore=tests/integration -q -n auto

# One file, or one test
uv run python -m pytest tests/test_tasks.py -v
uv run python -m pytest tests/test_models.py::TestModels::test_user_creation -v

# With coverage
uv run python -m pytest tests/ --ignore=tests/integration --cov=app --cov-report=html
```

`./run-tests.sh` does the same through `uv` and writes `htmlcov/index.html`.
The full suite needs the locked dev environment (`uv sync --dev`): it uses
`moto`, `pytest-xdist` and the `uv` command itself, which neither
`requirements.txt` nor the development container provides. Without `uv`, or in
the container (`docker compose exec vm-automation python -m pytest tests/...`),
run single files that need none of them. Live contract tests (`tests/live/`)
skip under `-n`; run them serially as `tests/live/README.md` describes.

The tests of the pages' views run `static/js/views` in Node (`tests/js_views.py`);
without `node` on `PATH` they skip, which CI does not allow. Some tests exercise
shell scripts and read the repository's documentation, so they need `bash`, `git`
and, for a few, POSIX file modes. One test in
`test_cloud_docs.py` (`test_headscale_rollback_restores_contents_and_keeps_the_live_mode`)
checks a `0644` mode and fails on a Windows checkout; run the suite on Linux
or WSL.

### A fast subset on Windows

The full suite does not import on native Windows: the application uses
`fcntl` and `termios`, which exist only on POSIX systems. These files import
neither and pass on Windows, which makes them a quick check for changes to the
tree guards, the VLAN pair audit, the Headscale policy renderer and the CI
scripts. They read the index of a real Git checkout (file modes and the
tracked tree), so run them from a clone, not from an extracted archive:

```bash
uv run python -m pytest -q \
  "tests/test_audit_vlan_pairs.py" "tests/test_headscale_policy.py" \
  "tests/test_public_repository.py" \
  "tests/test_ci_change_classifier.py" "tests/test_ci_test_accounting.py" \
  "tests/test_script_modes.py::test_every_directly_run_script_is_committed_executable" \
  "tests/test_script_modes.py::test_the_pair_audit_entry_points_are_committed_executable"
```

Anything else needs Linux, WSL or a Linux container. Tests that start a child
Python process pass `-X utf8` and decode its output as UTF-8, so they do not
depend on the Windows console code page.

## Tiers and skips in CI

`tests/accounting.toml` defines the two tiers CI runs, and only those two:
**unit** (`tests/` without `tests/integration/`, including the skipped live
contract tests) and **integration** (all of `tests/integration/`). Both
suites run with the `ci_inventory` pytest plugin (`.github/scripts/`), which
records the test ids the run collected, any collector that was skipped or
broken, and how each test ended. CI fails when:

- a test collected from the repository root belongs to no tier, or to both,
  or a module skips itself or fails while being collected;
- a suite's run did not collect exactly its tier's inventory;
- a tier reports a skip or an expected failure (`xfail`) that is not listed
  in that file, under `[[skip]]` or `[[xfail]]`, with exactly that test id and
  reason, or an expected failure passes. A new skip is a test that stopped
  running, so it needs an entry and a reason a reviewer can judge.

```bash
python3 .github/scripts/account_tests.py args unit      # the unit selection
python3 .github/scripts/account_tests.py tiers --out expected   # membership (Linux)
PYTHONPATH=.github/scripts CI_INVENTORY=run.json \
  uv run python -m pytest -p ci_inventory tests --ignore=tests/integration -q
python3 .github/scripts/account_tests.py report unit run.json
python3 .github/scripts/account_tests.py compare unit expected/unit.json run.json
```

## Layout

```
tests/
├── conftest.py                  # Fixtures: app, client, one SQLite file per test, template catalog helpers
├── accounting.toml              # CI tiers and the skips each tier may report
├── test_models.py, test_auth_routes.py, test_api_routes.py, test_config.py ...   # core app
├── test_admin_dashboard.py, test_lab_assignments.py, test_student_groups_*.py    # admin features
├── test_password_reset*.py, test_security_settings.py, test_session_version_migration.py
├── test_vm_*.py                 # VM creation, destroy safety, access control, cleanup, backend migration
├── test_tasks.py, test_orphan_reaper.py, test_alert_outbox.py, test_cross_worker_coordination.py
├── test_template_manager.py, test_templates_*.py, test_node_selection.py, test_admission_control.py
├── test_vlan_bands.py, test_vlan_allocator.py, test_network_protection.py, test_audit_vlan_pairs.py
├── test_koth_*.py               # King of the Hill: scoring, claim modes, scanner, routes, events, views
├── test_lab_jobs*.py, test_lab_job*.py, test_lab_destroy.py    # launch and destroy jobs
├── test_lab_view.py, test_lab_start.py, test_lab_topology.py   # what the pages show of a lab
├── test_proxmox_launch_claims.py, test_launch_proof.py          # launches nobody confirmed
├── test_student_exposure.py     # what a student's answers may contain
├── test_page_*.py, test_launch_page.py, test_student_views.py, test_staff_views.py, test_design_tokens.py
├── test_preview.py              # the preview starts and answers
├── lab_api.py, fixtures/lab_api/ # example answers of /api/labs, /api/jobs and /templates
├── test_headscale_policy.py, test_jumpbox_scripts.py, test_ops_scripts.py, test_deploy_*.py
├── test_release_*.py, test_preflight_env.py, test_dependency_lock.py
├── test_cloud_docs.py, test_public_repository.py   # guards over the docs, examples and the tree
├── test_live_contract_guards.py, test_live_cloud_contract_guards.py  # the live harness's safety guards
├── backends/                    # One contract suite for every backend; AWS/GCP against in-memory fakes
├── preview/                     # the portal with pretend data, and check_pages.py (docs/FRONTEND.md)
├── integration/                 # Playwright flows (tests/integration/README.md)
└── live/                        # Opt-in runs against real Proxmox, AWS and GCP (tests/live/README.md)
```

`tests/live/` is skipped unless `LIVE_PROXMOX=1`, `LIVE_AWS=1` or `LIVE_GCP=1`
and their variables are set, so `pytest tests/` and CI never open a
connection. See `tests/live/README.md`.

## Fixtures and conventions

- `app` and `client`: a Flask app with test configuration and its test client
  (`app.test_client()`; no real sockets).
- `create_test_templates_yaml()`: a throwaway template catalog.
- Mock Proxmox at the `proxmoxer.ProxmoxAPI` boundary. SMTP and webhooks are
  mocked as well.
- The `app` fixture gives every test its own SQLite database file
  (`tempfile.mkstemp()`), creates the tables in it and deletes the file after
  the test. A file, not `sqlite://` in memory: an in-memory engine shares one
  connection between threads, so a background thread could roll back the
  request thread's writes. MySQL is not needed. Behaviour that differs on
  MySQL (for example the KOTH flag index) has its own test that is skipped
  unless `KOTH_TEST_MYSQL_URL` names a disposable MySQL 8 server.
- A new backend goes into the shared contract suite
  (`tests/backends/test_backend_contract.py`), whose test bodies never change
  per backend.

## Test hooks in the scripts

These environment variables exist so tests can drive the operations scripts
without a real host; none is an operator setting and none belongs in
`scripts/site.env`:

| Variable | Read by | Effect |
|----------|---------|--------|
| `JUMPBOX_SYSROOT` | `scripts/jumpbox_configure.sh`, the remote script of `scripts/apply_headscale_policy.sh` | Prefixes every system path (`/etc/...`) so the script writes into a scratch tree. |
| `SEED_TEST_STUDENT=1`, `TEST_STUDENT_LOGIN_ID`, `TEST_STUDENT_PASSWORD` | `scripts/init_db.py` | Seed the integration suite's student; set only by `docker-compose.test.yml` (and a local test instance), never in production. |

(`JUMPBOX_LISTENERS`, `JUMPBOX_FACTS_PY`, `HEADSCALE_MEMFD_RUNNER` and
`HEADSCALE_SUMMARY_PY` are constants and embedded scripts inside the scripts,
not variables; see `docs/JUMPBOX.md`, "Script internals and test hooks".)

## Writing new tests

1. Add `tests/test_<feature>.py` and use the fixtures from `conftest.py`.
2. Name tests `test_<feature>_<scenario>`.
3. Mock external dependencies (Proxmox API, cloud SDKs, SMTP, webhooks).
4. Make the test able to fail for the bug it guards: a test that cannot go
   red is not a check.

```python
def test_vm_creation_success(app, client):
    """Test successful VM creation"""
    with app.app_context():
        ...
```

## Troubleshooting

- **Import errors**: run from the repository root.
- **Database errors**: each test builds its own SQLite database file; MySQL
  is not required.
- **Missing dependencies**: `uv sync` (or `pip install -r requirements.txt`).
