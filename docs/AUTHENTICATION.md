# Authentication System

This application includes a secure user authentication system that allows students to register and login using their Canvas login IDs.

## Overview

- **Student Registration**: Students must be whitelisted (from Canvas CSV) before they can register
- **Password Security**: Passwords are hashed using werkzeug.security (PBKDF2)
- **Session Management**: Secure session cookies signed with SECRET_KEY
- **Admin Accounts**: Support for multiple administrator accounts (instructor and TAs)
- **Session Duration**: 2 hours by default (`PERMANENT_SESSION_LIFETIME`)

## Environment Variables

Add these to your `.env` file:

```bash
# Session security key (required)
SECRET_KEY=your-random-secret-key-here

# Bootstrap admin account
ADMIN_LOGIN_ID=admin
ADMIN_PASSWORD=<choose-a-password>

# Additional admin users (comma-separated Canvas login IDs)
ADMIN_USERS=ta1loginid,ta2loginid
```

### Generating a Secure SECRET_KEY

For production, generate a secure random key:

```python
import secrets
print(secrets.token_hex(32))
```

## Setup Instructions

### 1. Import Student Whitelist

First, export your Canvas gradebook as CSV and import the student login IDs:

```bash
# Copy your Canvas CSV into the checkout's data/ directory, which the app
# container mounts at /app/data, then run the import script on that path
cp gradebook.csv data/gradebook.csv
docker compose exec vm-automation python scripts/import_students.py /app/data/gradebook.csv
```

The script will:
- Parse the Canvas CSV file (a full gradebook export, or just `SIS User ID` and `SIS Login ID`)
- Extract student login IDs (SIS Login ID column)
- Add them to the `student_whitelist` table with the next free entry/internal VLAN pair from `VLAN_BANDS`
- Skip duplicate entries

Example output:
```
Importing students from ./gradebook.csv...
  Added jdoe1: Doe, Jane
  Added asmith2: Smith, Alex
  ...
✓ Import complete!
  Imported: 89
  Skipped: 0
  Total in whitelist: 89
```

### 2. Configure Admin Accounts

#### Bootstrap Admin Account

The first run creates an admin from `ADMIN_LOGIN_ID` and `ADMIN_PASSWORD`.
Development and test environments retain convenient defaults. Production
refuses to seed an admin when the password is missing, a known default, or
shorter than 16 characters, so set a unique value before startup.

#### Additional Admin Accounts (TAs)

To grant admin privileges to your TAs, add their Canvas login IDs to the `ADMIN_USERS` variable in `.env`:

```bash
ADMIN_USERS=jsmith,mjones,taname
```

**How it works:**
1. TAs register normally with their Canvas login ID
2. System automatically grants admin privileges if their login ID is in `ADMIN_USERS`
3. Existing users can be promoted to admin by adding them to `ADMIN_USERS` and restarting the container

**Lab networks.** An account gets its own pair of lab networks from its roster row when it registers. The bootstrap admin has no roster row and therefore no networks: it can launch group labs for a student group, but no lab for itself. To try labs on your own networks, register a roster account and make it an admin. Such an account keeps its pair when a later roster comes in, and the new roster's students are numbered around it.

If `/create` answers that the roster gives your lab networks to another person too, a roster imported with release 2.3.0 or earlier handed out the same pair twice. Until it is corrected, that person cannot register either, and could reach labs on these networks. Correct it in this order, because a machine stays on its networks when the account loses them:

1. Pause launches, so that none starts on these networks meanwhile: block `POST /create` at the ingress, or disable the account on the people page (another administrator has to do that). Then wait until no launch is in progress. This query must return 0:

   ```sql
   SELECT COUNT(*) FROM vmid_reservations WHERE expires_at > UNIX_TIMESTAMP();
   ```

2. Destroy every individual lab of the account on the **all labs** page. This query must return 0:

   ```sql
   SELECT COUNT(*) FROM vm_records v JOIN users u ON u.id = v.created_by_user_id
   WHERE u.login_id = '<login>' AND v.owner_group_id IS NULL AND v.koth_game_id IS NULL AND v.destroyed = 0;
   ```

3. Take the networks away from the account:

   ```sql
   UPDATE users SET entry_vlan_tag = NULL, internal_vlan_tag = NULL WHERE login_id = '<login>';
   ```

4. If the account is still on the roster, or needs labs of its own, give it a new pair now: `python scripts/migrate_add_vlan.py` in the portal container gives every account without a complete pair a free one. The network policy cannot be rendered while a login on the roster has an account without one. An administrator who is not on the roster can go without, and then launches labs for student groups only.
5. If the site uses Headscale, run `scripts/apply_headscale_policy.sh --apply`, then run it again without `--apply`: it must report `nothing to do`.
6. Allow launches again.

**Taking the role away.** Destroy a person's staff-only labs before you remove their admin role. A staff-only lab that they launched with "Just me" is hidden from the account at once, but it keeps running until it expires, and until then the person can still reach its machines over the VPN. Admins still see it on the **all labs** page and can destroy it. While it runs, the account cannot launch an individual lab of its own.

### 3. Database Initialization

The authentication tables are created automatically when you start the application:

```bash
docker compose up -d
```

Tables created:
- `users` - User accounts with passwords and admin flags
- `student_whitelist` - Whitelisted Canvas login IDs

## Pages

A browser uses three forms: `/` (sign in), `/register` and `/reset-password`.
Somebody who is signed in is sent on from `/` and `/register` to `/launch`.
`/reset-password` shows its form to everybody, because a redirect would carry a
reset link's token along. A new password ends the sessions of its own account
only: if the browser is signed in as somebody else, the page says as whom and
offers "Sign out". A page that needs a sign-in sends the person to
`/?next=<page>`; only pages of this portal are accepted there. The staff pages
answer 403 to anyone else.

Pages and JSON answers for a signed-in person are not stored by browsers or
proxies (`Cache-Control: private, no-store`), and neither are the answers of
`/auth/*`. The VPN key is never in a
page: the vpn page fetches it from `/auth/me` when somebody presses "show" or
"copy".

## API Endpoints

### Register New Account

**POST** `/auth/register`

Request body:
```json
{
  "login_id": "jdoe1",
  "sis_user_id": "123456789",
  "password": "mypassword123",
  "email": "jdoe1@example.edu"
}
```

Response:
```json
{
  "success": true,
  "message": "Account created successfully",
  "user": {
    "id": 1,
    "login_id": "jdoe1",
    "full_name": "Jane Doe",
    "is_admin": false,
    "created_at": "2026-01-27T10:00:00"
  }
}
```

**Validation:**
- Login ID must exist in student whitelist, and `sis_user_id` (nine digits) must match the whitelist row's SIS User ID; a row without one cannot register
- `email` is optional
- Password must be at least 8 characters
- Login ID must be unique (no duplicate accounts)

An unknown login ID, a wrong SIS User ID and an existing account all get the
same message, so the form does not reveal who is on the roster or who has
registered. Too many failed attempts get status 429 ("Attempt limits" below).

### Login

**POST** `/auth/login`

Request body:
```json
{
  "login_id": "jdoe1",
  "password": "mypassword123"
}
```

Response:
```json
{
  "success": true,
  "message": "Login successful",
  "user": {
    "id": 1,
    "login_id": "jdoe1",
    "full_name": "Jane Doe",
    "is_admin": false,
    "last_login": "2026-01-27T21:30:00"
  }
}
```

A wrong login ID or password returns `"success": false` with status 200, a
disabled account 403, and too many failed attempts 429.

### Logout

**POST** `/auth/logout`

Response:
```json
{
  "success": true,
  "message": "Logged out successfully"
}
```

### Check Authentication Status

**GET** `/auth/check`

Response (authenticated):
```json
{
  "authenticated": true,
  "user": {
    "id": 1,
    "login_id": "jdoe1",
    "full_name": "Jane Doe",
    "is_admin": false
  }
}
```

Response (not authenticated):
```json
{
  "authenticated": false
}
```

### Get Current User

**GET** `/auth/me`

Requires authentication.

Response:
```json
{
  "success": true,
  "user": {
    "id": 1,
    "login_id": "jdoe1",
    "full_name": "Jane Doe",
    "email": "jdoe1@example.edu",
    "is_admin": false,
    "entry_vlan_tag": 101,
    "internal_vlan_tag": 201,
    "created_at": "2026-01-27T10:00:00",
    "last_login": "2026-01-27T21:30:00",
    "disabled": false,
    "headscale_key": "<only under VPN_MODE=headscale>"
  }
}
```

## Protected Routes

### Using the @login_required Decorator

Protect routes that require authentication:

```python
from app.auth import login_required

@vm_creation_bp.route('/create', methods=['POST'])
@login_required
def create_vm():
    # User must be logged in to access this
    return jsonify({'success': True})
```

### Using the @admin_required Decorator

Protect routes that require admin privileges:

```python
from app.auth import admin_required

@api.route('/admin/users', methods=['GET'])
@admin_required
def list_users():
    # Only admins can access this
    return jsonify({'users': [...]})
```

**Response Codes:**
- `401 Unauthorized` - User not logged in
- `403 Forbidden` - User logged in but not an admin

## Session Management

Sessions are signed cookies (Flask's client-side session; there is no server-side session store). Logging out, a password reset and disabling an account each revoke every copy of a cookie through `User.session_version`:
- **Duration**: 2 hours by default (`PERMANENT_SESSION_LIFETIME`, in seconds, default `7200`). The cookie is permanent and Flask's default `SESSION_REFRESH_EACH_REQUEST` renews it on requests, so a session that stays in use is not cut off at a fixed two-hour deadline; it expires after two hours without a request
- **Security**: Cookies are signed with `SECRET_KEY`; Secure, HttpOnly and SameSite follow `SESSION_COOKIE_SECURE`, `SESSION_COOKIE_HTTPONLY` and `SESSION_COOKIE_SAMESITE` (README, "Application, proxy, and image environment")

Session data includes:
```python
session['user_id'] = user.id
session['session_version'] = user.session_version
session['login_id'] = user.login_id
session['full_name'] = user.full_name
session['is_admin'] = user.is_admin
```
Authorize through `get_authenticated_user()` / `@login_required`, never through `session['user_id']` alone.

## Attempt limits

Sign-in and registration each limit failed attempts over the last 15 minutes.
Neither form uses up the other's allowance or that of the password reset.

| Failed attempts counted for | Limit | Why |
|-----------------------------|-------|-----|
| One login ID from one address | 10 | Stops guessing one account |
| One address, any login ID | 100 | Stops a sweep over many accounts; loose because a whole class can share one campus address |
| One login ID, any address | 50 | Stops guessing one account from many addresses; one address adds at most 10, so it cannot lock a classmate out elsewhere |

Past a limit the form answers 429, even to the right password, until enough
failures are older than 15 minutes. The counts are in the
`password_reset_failures` table, so every gunicorn worker shares them and a
restart does not clear them.

An attempt counts from the moment it arrives and is given back when it succeeds.
So attempts still being checked use the limits too, and one cut off by a crash
stays counted for 15 minutes. While the counts cannot be written, both forms
answer 503 and check nothing.

**Locking someone out on purpose.** Someone who controls five or more addresses
can fill the 50 for one login ID. That person then cannot sign in from anywhere
for up to 15 minutes. Refused attempts do not extend this, but new failures once
it ends can renew it. Sessions that are already signed in keep working, and a
reset link does not lift the limit. To help the student at once, clear the
sign-in counts in MySQL. Doing so also forgets real guessing, so check the access
log for the addresses to block if it happens again:

```sql
DELETE FROM password_reset_failures WHERE scope LIKE 'login%';
```

**Behind a reverse proxy, set `TRUSTED_PROXY_HOPS`** to the number of proxies in
front of the portal. With `0`, the default, the portal ignores
`X-Forwarded-For`, sees the proxy as the only client, and 100 failed sign-ins
from anyone block everyone. `docker-compose.prod.yml` sets `1` for the bundled
Caddy, which replaces any `X-Forwarded-For` a client sends. In production the
portal logs a warning at startup while the value is `0`. Do not set it higher
than the real number of proxies: clients could then choose their own address.

The proxy itself must see real client addresses. If Caddy's access log shows
Docker's gateway as `remote_ip` for many people, for example for IPv6 visitors
on a Docker network without IPv6, those people share one per-address limit.

## Requests from other websites

The portal refuses a `POST`, `PUT`, `PATCH` or `DELETE` that a browser sent on
behalf of another website, with status 403. It reads the `Sec-Fetch-Site`
header, or, when a browser does not send that, compares the host in `Origin`
with the request's `Host`. Clients that send neither, such as curl and scripts,
are not affected.

A proxy in front of the portal must pass the original `Host` header on. The
bundled Caddy does. With nginx, use `proxy_set_header Host $http_host;`. If the
portal's own forms are refused, the log line `Refused a cross-site` shows the
three headers it compared.

## Database Schema

### users Table

| Column | Type | Description |
|--------|------|-------------|
| id | INTEGER | Primary key |
| login_id | VARCHAR(100) | Canvas login ID (unique) |
| password_hash | VARCHAR(255) | Hashed password |
| email | VARCHAR(255) | Optional email |
| full_name | VARCHAR(255) | Full name from Canvas |
| is_admin | BOOLEAN | Admin privileges flag |
| created_at | DATETIME | Account creation timestamp |
| last_login | DATETIME | Last successful login |

### student_whitelist Table

| Column | Type | Description |
|--------|------|-------------|
| id | INTEGER | Primary key |
| login_id | VARCHAR(100) | Canvas login ID (unique) |
| full_name | VARCHAR(255) | Student's full name |
| student_id | VARCHAR(100) | Canvas student ID |
| section | VARCHAR(100) | Course section |
| added_at | DATETIME | Import timestamp |

## Security Best Practices

### Production Deployment

1. **Change Default Credentials**
   ```bash
   ADMIN_PASSWORD=use-a-strong-random-password
   ```

2. **Generate Secure SECRET_KEY**
   ```bash
   SECRET_KEY=$(python -c "import secrets; print(secrets.token_hex(32))")
   ```

3. **Use HTTPS**
   - Deploy behind a reverse proxy (nginx/traefik)
   - Enable SSL/TLS certificates

4. **Password Requirements**
   - Minimum 8 characters (enforced)
   - Consider adding complexity requirements

5. **Regular Updates**
   - Keep dependencies up to date
   - Monitor security advisories

### Docker Secrets

For Docker Swarm deployments, use secrets instead of environment variables:

```yaml
services:
  vm-automation:
    secrets:
      - secret_key
      - admin_password
```

## Troubleshooting

### "We could not create an account with that login ID and SIS User ID"

**Cause**: The login ID is not in the whitelist, the SIS User ID does not match
its whitelist row (or the row has none), or the student has already registered.

**Solution**: Look for the student on the people page. If the account exists,
the student signs in or gets a reset link. Otherwise:
1. Export latest Canvas gradebook as CSV
2. Run import script: `docker compose exec vm-automation python scripts/import_students.py /path/to/csv` (the container name and Compose file are your deployment's; the CSV must be readable inside the container)

### "Account has been disabled"

A roster import can add the login to the whitelist, but it does not enable
an old account. The roster import warns by count; use `--verbose` in a
private terminal to see the logins. The group YAML import warns too. It
does not add or move a disabled account.

Delete an old account only if the student is allowed to register again and
needs a new account. Back up the database first. Leave foreign key checks
on and leave the current whitelist row in place.

1. Find the old account in MySQL. Confirm `disabled = 1` and `is_admin = 0`.
   Use the returned `id` in the remaining commands.

   ```sql
   SELECT id, login_id, disabled, is_admin, created_at, last_login
   FROM users WHERE login_id = '<login>';
   ```

2. Check for live personal deployments. If the count is not zero, destroy
   those labs through the portal and check again.

   ```sql
   SELECT COUNT(*) FROM vm_records
   WHERE created_by_user_id = <id>
     AND (destroyed = 0 OR destroyed IS NULL) AND owner_group_id IS NULL;
   ```

3. Run the remaining SQL in one transaction. Clear the account reference
   from the VM records; the column accepts `NULL`. Do not delete the VM
   records. A live group guest would become untracked and KoTH would lose
   its deployment history. If the account submitted KoTH flags, clear the
   user reference there as well to keep the submissions and team scores.

   ```sql
   START TRANSACTION;
   UPDATE vm_records SET created_by_user_id = NULL WHERE created_by_user_id = <id>;
   UPDATE koth_flag_submissions SET submitted_by_user_id = NULL WHERE submitted_by_user_id = <id>;
   ```

4. Delete the account's `student_lab_assignments` rows. These rows prevent
   the account deletion because they reference the user. Before removing
   the last assignment for a lab that must remain restricted, assign it to
   other intended students or disable the lab.

   ```sql
   DELETE FROM student_lab_assignments WHERE user_id = <id>;
   ```

5. Delete just the obsolete account. MySQL removes its
   `student_group_members` rows through `ON DELETE CASCADE`. Run `COMMIT;`
   only if `ROW_COUNT()` returns `1`. Otherwise run `ROLLBACK;`. If a
   foreign key blocks the deletion, inspect the named reference before
   retrying. Do not turn off foreign key checks.

   ```sql
   DELETE FROM users WHERE id = <id> AND login_id = '<login>'
     AND disabled = 1 AND is_admin = 0;
   SELECT ROW_COUNT();
   ```

The student can now register with the current whitelist entry. Import the
group YAML again after the student registers.

### Admin Account Not Working

**Cause**: Admin account not created or `ADMIN_USERS` not configured.

**Solution**:
1. Check `.env` has `ADMIN_LOGIN_ID` and `ADMIN_PASSWORD`
2. Verify `ADMIN_USERS` contains the correct login IDs
3. Restart containers: `docker compose restart`
4. Check logs: `docker logs proxmox-vm-automation`

### Session Expires Too Quickly

**Cause**: The default session lifetime is 2 hours of inactivity (each request renews it).

**Solution**: Set `PERMANENT_SESSION_LIFETIME` (seconds) in `.env`, for example `PERMANENT_SESSION_LIFETIME=28800` for 8 hours. `docker-compose.prod.yml` passes it through.

### "Authentication required" on Valid Session

**Cause**: Session cookies not persisted or SECRET_KEY changed.

**Solution**:
1. Ensure browser accepts cookies
2. Don't change `SECRET_KEY` after users have logged in
3. Check that the Secure cookie flag matches how you reach the site (HTTPS through Caddy in production)

## Manual User Management

### Promote User to Admin

```python
docker exec -it proxmox-vm-automation python
>>> from app import create_app, db
>>> from app.models import User
>>> app = create_app()
>>> with app.app_context():
...     user = User.query.filter_by(login_id='studentid').first()
...     user.is_admin = True
...     db.session.commit()
```

### Reset User Password

```python
docker exec -it proxmox-vm-automation python
>>> from app import create_app, db
>>> from app.models import User
>>> app = create_app()
>>> with app.app_context():
...     user = User.query.filter_by(login_id='studentid').first()
...     user.set_password('newpassword')
...     db.session.commit()
```

### List All Users

```python
docker exec -it proxmox-vm-automation python
>>> from app import create_app, db
>>> from app.models import User
>>> app = create_app()
>>> with app.app_context():
...     users = User.query.all()
...     for u in users:
...         print(f"{u.login_id}: {u.full_name} (Admin: {u.is_admin})")
```

## Password recovery

An admin issues a one-time reset link on the people page (`POST /admin/students/<id>/reset-link`), or, only with `SELF_SERVICE_PASSWORD_RESET=true`, a student resets with the login ID and roster SIS ID. See the README's "Password recovery". Setting a password by hand with `set_password` (above) does not sign out the student's existing sessions; prefer a reset link.

## Support

For issues or questions about authentication:
1. Check application logs: `docker logs <portal container>` (the container name is in your Compose file)
2. Verify environment variables in `.env`
3. Test API endpoints with curl or Postman
4. Review `AUTHENTICATION.md` (this file)
