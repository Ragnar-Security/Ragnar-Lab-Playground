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

```bash
# Terminal 1:
FLASK_ENV=testing DATABASE_URL=sqlite:///instance/test.db SECRET_KEY=test-key PROXMOX_HOST=fake PROXMOX_PASSWORD=fake uv run --no-sync python scripts/init_db.py
FLASK_ENV=testing DATABASE_URL=sqlite:///instance/test.db SECRET_KEY=test-key PROXMOX_HOST=fake PROXMOX_PASSWORD=fake uv run --no-sync python -m flask run --port 5099

# Terminal 2:
TEST_BASE_URL=http://localhost:5099 uv run --no-sync python -m pytest tests/integration/ -q -p no:cacheprovider
```

The server must be reachable at that address for every run: the tier waits for
`/auth/health` before it starts.

## What is where

| File | Covers |
|---|---|
| `test_image.py` | The image as `docker-compose.test.yml` starts it: sign-in, sign-out and the pages of each role |
| `test_account_pages.py` | Sign-in, registration, password reset and reset links |
| `test_student_pages.py` | Launch, My labs and VPN: states, lost answers, keyboard |
| `test_staff_pages.py` | Machines, people, groups, access and settings |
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
