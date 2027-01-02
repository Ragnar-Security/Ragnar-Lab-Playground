# Integration Tests

Browser tests with Playwright. Most serve a portal of their own from the test
process; `test_image.py` runs against the test stack.

## Setup

```bash
uv sync --dev
uv run playwright install chromium
```

## Running

### Option 1: Against the Docker test stack

```bash
docker compose -f docker-compose.test.yml up -d --build
uv run --no-sync python -m pytest tests/integration/ --base-url http://localhost:5099 -q -p no:cacheprovider
docker compose -f docker-compose.test.yml down -v
```

### Option 2: Against a local Flask server

The tests sign in with the accounts of the test stack, so the server needs the
same settings as `docker-compose.test.yml`. A relative SQLite path is under
`instance/`.

```bash
# Terminal 1:
export FLASK_ENV=development DATABASE_URL=sqlite:///test.db SECRET_KEY=test-key
export PROXMOX_HOST=fake PROXMOX_PASSWORD=fake
export ADMIN_LOGIN_ID=admin ADMIN_PASSWORD=testadmin123 ADMIN_USERS=admin
export SEED_TEST_STUDENT=1 TEST_STUDENT_PASSWORD=student-pass-123
export TEMPLATES_FILE="$PWD/tests/fixtures/templates.yaml"
uv run --no-sync python scripts/init_db.py
uv run --no-sync python -m flask run --port 5099

# Terminal 2:
TEST_BASE_URL=http://localhost:5099 uv run --no-sync python -m pytest tests/integration/ -q -p no:cacheprovider
```

The tests wait for `/auth/health` at that address before they start.

## What is where

| File | Covers |
|---|---|
| `test_image.py` | The image as `docker-compose.test.yml` starts it: sign-in, the pages of each role, and what is refused |
| `test_account_pages.py` | Sign-in and sign-out, registration, password reset and reset links |
| `test_student_pages.py` | Launch, My labs and VPN: states, lost answers, keyboard |
| `test_staff_pages.py` | All labs, people, groups, lab access and settings |
| `test_game_pages.py` | The player page and the page that runs a game |
| `test_patch.py` | Updating a page in place without losing focus |
| `test_policy.py` | The content security policy: what it stops, and that fonts, clipboard and links still work |
| `test_whole_portal.py` | From the browser to a pretend Proxmox server and back, with a portal in its own process that is killed and started again |

Helpers: `live_portal.py` serves a portal from the test process,
`portal_process.py` runs one as its own process, `proxmox_server.py` is the
pretend Proxmox API over HTTPS.

Every test fails if a page writes an error to the console (`conftest.py`), which
is also where a browser says what the content security policy stopped.

`test_whole_portal.py` uses SQLite by default. With `KOTH_TEST_MYSQL_URL`, which
names a disposable MySQL 8 server, it runs the portal as in production (gunicorn
and MySQL); then run it without `-n`.
