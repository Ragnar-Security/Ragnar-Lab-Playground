#!/bin/bash
# Production Deployment Quick Start Script
# This script helps set up the production environment.
#
# It writes .env in the current directory: generated SECRET_KEY and database
# passwords plus the Proxmox connection. Every answer is collected before the
# file is touched, and the file is replaced in one atomic rename, so an
# interrupted run leaves .env exactly as it was. Keeping an existing .env
# changes none of its values: the database volume and every signed session
# depend on them.

set -euo pipefail
umask 077

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# The preflight's parser reads .env the way Compose does.
ENV_PARSER="$HERE/scripts/preflight_env.py"

echo "======================================"
echo "Proxmox VM Automation - Production Setup"
echo "======================================"
echo

# Check if running as root
if [ "$EUID" -eq 0 ]; then
    echo "⚠️  Warning: Running as root. Consider using a non-root user with Docker access."
fi

# Check prerequisites
echo "Checking prerequisites..."

# Check Docker
if ! command -v docker &> /dev/null; then
    echo "❌ Docker is not installed. Please install Docker first."
    exit 1
fi
echo "✓ Docker found: $(docker --version)"

# Check Docker Compose
if ! docker compose version &> /dev/null; then
    echo "❌ Docker Compose is not installed. Please install Docker Compose first."
    exit 1
fi
echo "✓ Docker Compose found: $(docker compose version)"

if ! command -v python3 &> /dev/null; then
    echo "❌ python3 is not installed. It writes .env and tests the Proxmox connection."
    exit 1
fi

MODE=new
EXAMPLE_SITE_DOMAIN=lab.example.edu
if [ -f .env ]; then
    echo "⚠️  .env file already exists."
    read -r -p "Do you want to overwrite it? (y/N): " REPLY
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        MODE=overwrite
    else
        MODE=keep
        echo "Keeping existing .env file: none of its values is changed."
    fi
fi

PROXMOX_HOST=
PROXMOX_USER=
PROXMOX_TOKEN_ID=
PROXMOX_TOKEN_SECRET=
PROXMOX_PASSWORD=

if [ "$MODE" != keep ]; then
    echo
    echo "======================================"
    echo "Proxmox Configuration"
    echo "======================================"
    read -r -p "Enter Proxmox host (IP or hostname): " PROXMOX_HOST
    read -r -p "Enter the Proxmox user that owns the API token (or logs in) [root@pam]: " PROXMOX_USER
    PROXMOX_USER=${PROXMOX_USER:-root@pam}
    echo "An API token is recommended: it can be limited to what the portal needs"
    echo "and revoked on its own (pveum user token add <user> <name>)."
    read -r -p "Enter the API token name (the part after '!'), or leave empty to use a password: " PROXMOX_TOKEN_ID
    if [ -n "$PROXMOX_TOKEN_ID" ]; then
        IFS= read -r -s -p "Enter the API token secret: " PROXMOX_TOKEN_SECRET
        echo
    else
        echo "⚠️  WARNING: a password gives the portal every privilege of $PROXMOX_USER,"
        echo "   and it cannot be limited or revoked without changing the password."
        echo "   Prefer an API token."
        IFS= read -r -s -p "Enter Proxmox password: " PROXMOX_PASSWORD
        echo
    fi
fi

# Write .env. Values travel through the environment, never through argv or
# source code. New values are single-quoted, which Compose and the preflight
# read literally ($, # and spaces included).
echo
echo "Writing .env..."
SETUP_MODE="$MODE" \
SETUP_EXAMPLE_SITE_DOMAIN="$EXAMPLE_SITE_DOMAIN" \
SETUP_PROXMOX_HOST="$PROXMOX_HOST" \
SETUP_PROXMOX_USER="$PROXMOX_USER" \
SETUP_PROXMOX_TOKEN_ID="$PROXMOX_TOKEN_ID" \
SETUP_PROXMOX_TOKEN_SECRET="$PROXMOX_TOKEN_SECRET" \
SETUP_PROXMOX_PASSWORD="$PROXMOX_PASSWORD" \
python3 - "$ENV_PARSER" <<'PY'
import importlib.util
import os
import secrets
import sys
import tempfile

spec = importlib.util.spec_from_file_location('preflight_env', sys.argv[1])
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)

GENERATED = {
    'SECRET_KEY': lambda: secrets.token_hex(32),
    'MYSQL_ROOT_PASSWORD': lambda: secrets.token_urlsafe(32),
    'MYSQL_PASSWORD': lambda: secrets.token_urlsafe(24),
}
PROXMOX_KEYS = ('PROXMOX_HOST', 'PROXMOX_USER', 'PROXMOX_TOKEN_ID',
                'PROXMOX_TOKEN_SECRET', 'PROXMOX_PASSWORD')


def problems_with(answers):
    """What makes the answers unusable, naming keys and never values."""
    problems = []
    for key, value in answers.items():
        # A single-quoted Compose value cannot hold a backslash before its
        # closing quote, and the app's own .env reader treats backslashes
        # differently from Compose; control characters end the line.
        if any(char == '\\' or ord(char) < 0x20 or ord(char) == 0x7f for char in value):
            problems.append(f'{key}: contains a backslash or a control character, '
                            'which a .env file cannot hold reliably')
    if not answers['PROXMOX_HOST'].strip():
        problems.append('PROXMOX_HOST: is empty')
    if not answers['PROXMOX_TOKEN_ID'] and not answers['PROXMOX_PASSWORD']:
        problems.append('PROXMOX_PASSWORD: is empty; enter a password or an API token')
    problems += [f'{key}: {problem}' for key, problem in preflight.policy.proxmox_token_problems(
        answers['PROXMOX_USER'], answers['PROXMOX_TOKEN_ID'],
        answers['PROXMOX_TOKEN_SECRET'], production=True)]
    return problems


def quoted(value):
    return "'" + value.replace("'", "\\'") + "'"


mode = os.environ['SETUP_MODE']
text = open('.env' if mode == 'keep' else '.env.example', encoding='utf-8', newline='').read()
# The reader follows Compose's assignment boundaries: a line inside a
# multi-line quoted value is part of that value, never an assignment.
assignments = preflight.scan_env(text)
current = {assignment.key: assignment.value for assignment in assignments}

if mode == 'keep':
    # Only a secret that is absent or empty is generated: one with a value
    # may already be in the database volume or signing live sessions.
    updates = {key: make() for key, make in GENERATED.items() if not current.get(key)}
else:
    answers = {key: os.environ[f'SETUP_{key}'] for key in PROXMOX_KEYS}
    problems = problems_with(answers)
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        print('Nothing was written.', file=sys.stderr)
        sys.exit(1)
    updates = {key: make() for key, make in GENERATED.items()}
    updates.update(answers)
    if mode == 'overwrite':
        with open('.env', 'rb') as live:
            previous = live.read()
        domain = preflight.parse_env(previous.decode('utf-8')).get('SITE_DOMAIN', '')
        if domain and domain != os.environ['SETUP_EXAMPLE_SITE_DOMAIN']:
            updates['SITE_DOMAIN'] = domain

if not updates:
    print('✓ .env already holds every generated secret; nothing was changed')
    sys.exit(0)

# Replace each updated key's assignments, and nothing else: every other byte
# of the file is kept as it was.
pieces = []
position = 0
written = set()
for assignment in assignments:
    if assignment.key not in updates:
        continue
    pieces.append(text[position:assignment.start])
    position = assignment.end
    if assignment.key in written:
        # Compose lets a later assignment win, so drop any repeat with its
        # line break.
        if text[position:position + 1] == '\n':
            position += 1
        continue
    pieces.append(f'{assignment.key}={quoted(updates[assignment.key])}')
    written.add(assignment.key)
pieces.append(text[position:])
result = ''.join(pieces)
missing = [f'{key}={quoted(value)}\n' for key, value in updates.items() if key not in written]
if missing and result and not result.endswith('\n'):
    result += '\n'
result += ''.join(missing)

# mkstemp creates the file 0600; the rename replaces .env in one step.
fd, temporary = tempfile.mkstemp(dir='.', prefix='.env.', suffix='.tmp')
try:
    with os.fdopen(fd, 'w', encoding='utf-8', newline='') as handle:
        handle.write(result)
        handle.flush()
        os.fsync(handle.fileno())
    if mode == 'overwrite':
        backup_fd, backup = tempfile.mkstemp(dir='.', prefix='.env.backup.')
        try:
            with os.fdopen(backup_fd, 'wb') as saved:
                saved.write(previous)
                saved.flush()
                os.fsync(saved.fileno())
        except BaseException:
            os.unlink(backup)
            raise
        print(f'✓ Previous .env saved to {backup} (mode 600)')
    os.replace(temporary, '.env')
except BaseException:
    os.unlink(temporary)
    raise
print('✓ .env written with ' + ', '.join(sorted(updates)))
PY

# Test Proxmox connection with the values exactly as .env now holds them.
echo
echo "Testing Proxmox connection..."
python3 - "$ENV_PARSER" <<'PY' || echo "⚠️  Connection test failed. Please verify credentials."
import importlib.util
import sys

spec = importlib.util.spec_from_file_location('preflight_env', sys.argv[1])
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)
env = preflight.parse_env(open('.env', encoding='utf-8').read())

from proxmoxer import ProxmoxAPI

secrets_in_use = [value for value in (env.get('PROXMOX_TOKEN_SECRET'),
                                      env.get('PROXMOX_PASSWORD')) if value]
try:
    verify = env.get('PROXMOX_CA_BUNDLE') or (
        (env.get('PROXMOX_VERIFY_SSL') or 'true').lower() != 'false')
    credentials = {'user': env.get('PROXMOX_USER', '')}
    if env.get('PROXMOX_TOKEN_ID') and env.get('PROXMOX_TOKEN_SECRET'):
        credentials.update(token_name=env['PROXMOX_TOKEN_ID'],
                           token_value=env['PROXMOX_TOKEN_SECRET'])
    else:
        credentials['password'] = env.get('PROXMOX_PASSWORD', '')
    px = ProxmoxAPI(env.get('PROXMOX_HOST', ''), verify_ssl=verify, **credentials)
    version = px.version.get()
    print('✓ Successfully connected to Proxmox version:', version['version'])
except Exception as error:
    message = f'{type(error).__name__}: {error}'
    for secret in secrets_in_use:
        for form in {secret, repr(secret)[1:-1]}:
            message = message.replace(form, '[redacted]')
    print('❌ Failed to connect to Proxmox:', message)
    sys.exit(1)
PY

# Check templates.yaml
echo
if [ ! -f templates.yaml ]; then
    echo "⚠️  templates.yaml not found. You need to create it before deploying."
    echo "See PRODUCTION_DEPLOYMENT.md for template configuration."
else
    echo "✓ templates.yaml found"
fi

# Create required directories
echo
echo "Creating required directories..."
mkdir -p data backups
chmod 755 data backups
echo "✓ Directories created"

# Set permissions
echo
echo "Setting file permissions..."
chmod 600 .env
chmod 755 scripts/*.sh 2>/dev/null || true
echo "✓ Permissions set"

# Summary
echo
echo "======================================"
echo "Setup Complete!"
echo "======================================"
echo
echo "Important credentials have been saved to .env"
echo "Please review and update .env with your specific settings."
echo
echo "Next steps:"
echo "1. Review and configure templates.yaml"
echo "2. Check .env: python3 scripts/preflight_env.py .env"
echo "3. Deploy with: docker compose -f docker-compose.prod.yml up -d --build"
echo "4. Check logs: docker compose -f docker-compose.prod.yml logs -f"
site_domain="$(python3 - "$ENV_PARSER" <<'PY'
import importlib.util
import os
import sys

spec = importlib.util.spec_from_file_location('preflight_env', sys.argv[1])
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)
with open('.env', encoding='utf-8') as handle:
    env = preflight.parse_env(handle.read())
print(os.environ.get('SITE_DOMAIN', env.get('SITE_DOMAIN', '')))
PY
)"
if [ -n "$site_domain" ] && [ "$site_domain" != "$EXAMPLE_SITE_DOMAIN" ]; then
    echo "5. Access at: https://$site_domain"
else
    echo "5. Set SITE_DOMAIN in .env, then access the site over HTTPS"
fi
echo
echo "⚠️  IMPORTANT SECURITY REMINDERS:"
echo "- Change admin password immediately after first login"
echo "- Review firewall rules"
echo "- Point SITE_DOMAIN at this server so Caddy can provision HTTPS"
echo "- Set up automated backups (scripts/backup-database.sh)"
echo
echo "For detailed documentation, see PRODUCTION_DEPLOYMENT.md"
echo
