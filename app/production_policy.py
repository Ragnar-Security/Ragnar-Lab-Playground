"""Production rules for secrets and security settings.

Shared by app.config (startup), scripts/init_db.py (admin seeding) and
scripts/preflight_env.py (the operator's .env, checked on the Docker host
before `docker compose up`). Stdlib only, with no package-relative imports:
the preflight loads this file by path, so it runs without Flask and the
app's other dependencies and without executing app/__init__.py.

Every check takes a value and returns a problem message or None. Messages
never include the value, because the values are secrets.
"""

import os
import re

NON_PRODUCTION_ENVS = frozenset({'development', 'testing'})

MIN_SECRET_KEY_LENGTH = 32
# Stricter than the 8 characters students need: the seeded admin is the one
# account that controls every VM and every other account, and anyone can
# try it at /auth/login. Generate one with: python -c 'import secrets;
# print(secrets.token_urlsafe(24))'
MIN_ADMIN_PASSWORD_LENGTH = 16
# Values published in this repository's examples, docs and test stacks.
# Anyone can read them, so a key or password equal to one is no secret.
KNOWN_SECRET_KEYS = frozenset({
    'change-this-to-a-random-secret-key-in-production',
    'your-random-secret-key-here',
    'your-secret-key-here-use-secrets.token-hex',
    'generate-with-python-secrets-token-hex-32',
    'test-secret-key-for-integration',
    'test-secret-key',
    'test-key',
    'test',
    'dev',
    'secret',
    'changeme',
})
KNOWN_DB_PASSWORDS = frozenset({
    '',
    'vmpassword',
    'rootpassword',
    'password',
    'changeme',
    'strong-user-password-change-this',
    'strong-root-password-change-this',
})
KNOWN_ADMIN_PASSWORDS = frozenset({
    'admin',
    'admin123',
    'changethispassword123',
    'change-this-password-immediately',
})

SAMESITE_VALUES = {'lax': 'Lax', 'strict': 'Strict', 'none': 'None'}
_TRUE = frozenset({'1', 'true', 'yes', 'on'})
_FALSE = frozenset({'0', 'false', 'no', 'off'})


def normalized_flask_env(raw):
    """FLASK_ENV as every production decision reads it."""
    return (raw or '').strip().lower()


def is_production_env(raw):
    """Anything but an explicit development or testing FLASK_ENV is
    production, so an unset or misspelled value gets the strict checks."""
    return normalized_flask_env(raw) not in NON_PRODUCTION_ENVS


def parse_bool(raw):
    """True/False for a recognised boolean string, None for empty or unknown."""
    value = (raw or '').strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return None


def secret_key_problem(value):
    key = (value or '').strip()
    if not key or key.lower() in KNOWN_SECRET_KEYS or len(key) < MIN_SECRET_KEY_LENGTH:
        # Anyone who knows the signing key can forge a session cookie for
        # any user_id, including the first admin.
        return (f"must be a unique random value of at least {MIN_SECRET_KEY_LENGTH} "
                f"characters. Generate one with: "
                f"python -c 'import secrets; print(secrets.token_hex(32))'")
    return None


def db_password_problem(value):
    if (value or '').strip().lower() in KNOWN_DB_PASSWORDS:
        return "is empty or a published example database password"
    return None


def admin_password_problem(value):
    password = (value or '').strip()
    if (not password or password.lower() in KNOWN_ADMIN_PASSWORDS
            or len(password) < MIN_ADMIN_PASSWORD_LENGTH):
        return (f"must be an operator-supplied password of at least "
                f"{MIN_ADMIN_PASSWORD_LENGTH} characters that is not a known default")
    return None


# proxmoxer sends a token as `Authorization: PVEAPIToken=<user>!<name>=<secret>`.
# A space, newline or control character in any part makes that header invalid,
# and the HTTP stack's error message then repeats the whole header, secret
# included. The user and token name follow Proxmox's own schema
# (pve-access-control: user_regex, realm_regex, token_subid_regex): the user
# part may hold anything but whitespace, ':' and '/', '!' included, because
# Proxmox splits a token ID at its last '!'. Secrets are the UUIDs Proxmox
# generates.
_PROXMOX_REALM = r'[A-Za-z][A-Za-z0-9._-]+'
_PROXMOX_TOKEN_NAME = re.compile(_PROXMOX_REALM)
_PROXMOX_USER_ID = re.compile(r'[^\s:/]+@' + _PROXMOX_REALM)
_PROXMOX_USER_ID_LENGTH = range(3, 65)
_HEADER_SAFE = re.compile(r'[!-~]+')
_UUID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')


def _has_control_character(value):
    return any(ord(char) < 0x20 or 0x7f <= ord(char) < 0xa0 for char in value)


def proxmox_token_problems(user, token_id, token_secret, production):
    """(key, problem) pairs for the Proxmox API token settings, never echoing
    a value. A token is optional, but its ID and secret come together."""
    token_id = token_id or ''
    token_secret = token_secret or ''
    if not token_id and not token_secret:
        return []
    if not token_secret:
        return [('PROXMOX_TOKEN_SECRET', 'is empty while PROXMOX_TOKEN_ID is set; '
                 'set both or neither')]
    if not token_id:
        return [('PROXMOX_TOKEN_ID', 'is empty while PROXMOX_TOKEN_SECRET is set; '
                 'set both or neither')]
    problems = []
    if not _PROXMOX_TOKEN_NAME.fullmatch(token_id):
        problems.append(('PROXMOX_TOKEN_ID', "must be the token name only: a letter, then "
                         "at least one letter, digit, '.', '-' or '_' (the user goes in "
                         "PROXMOX_USER)"))
    if not _HEADER_SAFE.fullmatch(token_secret):
        problems.append(('PROXMOX_TOKEN_SECRET', 'contains whitespace, control or non-ASCII '
                         'characters; check for a copied space or line break'))
    elif production and not _UUID.fullmatch(token_secret):
        problems.append(('PROXMOX_TOKEN_SECRET', 'is not a Proxmox token secret, which is '
                         'a UUID such as 01234567-89ab-cdef-0123-456789abcdef'))
    user = user or ''
    if (len(user) not in _PROXMOX_USER_ID_LENGTH or _has_control_character(user)
            or not _PROXMOX_USER_ID.fullmatch(user)):
        problems.append(('PROXMOX_USER', "must be a Proxmox user ID, user@realm, of 3 to 64 "
                         "characters without whitespace, control characters, ':' or '/', "
                         'when an API token is set'))
    return problems


def seed_admin_account(raw):
    """Whether init_db seeds the generic admin account: True when unset or
    empty (the historical behavior), False/True when recognised, None for an
    unrecognised value. None must be refused by the caller: a typo such as
    "flase" would otherwise quietly create the account the operator turned off."""
    if not (raw or '').strip():
        return True
    return parse_bool(raw)


def samesite_value(raw):
    """The canonical SameSite attribute, or None when `raw` is not valid.
    Unset or empty means Lax."""
    return SAMESITE_VALUES.get((raw or 'Lax').strip().lower())


def ca_bundle_problem(path):
    if not (os.path.isfile(path) and os.access(path, os.R_OK)):
        # Otherwise every Proxmox call fails later with an opaque TLS error.
        return "is not a readable file"
    return None


# How students reach their labs (docs/CLOUD_BACKENDS.md):
#   headscale  the course tailnet; the portal shows Tailscale setup and each
#              student's Headscale key (the default: every existing site)
#   external   a VPN the portal does not run (AWS Client VPN, a university
#              VPN, site-to-site); the portal shows VPN_NAME and the
#              operator's instructions, never a Headscale key
#   none       students are already on an internal network routed to the
#              labs: no VPN instructions at all. Labs stay private.
VPN_MODES = ('headscale', 'external', 'none')
DEFAULT_VPN_MODE = 'headscale'


def vpn_mode(raw):
    """VPN_MODE lower-cased; unset or empty means headscale. An unknown
    value is returned as written so vpn_problems() can refuse it."""
    return (raw or '').strip().lower() or DEFAULT_VPN_MODE


def vpn_problems(mode, url, instructions):
    """(key, problem) pairs for the VPN settings, never echoing a value."""
    if mode not in VPN_MODES:
        return [('VPN_MODE', f"must be one of {', '.join(VPN_MODES)}")]
    problems = []
    url = (url or '').strip()
    if mode == 'external' and not (url or (instructions or '').strip()):
        problems.append(('VPN_MODE', 'external needs VPN_INSTRUCTIONS_URL or '
                         'VPN_INSTRUCTIONS, or students are told nothing'))
    if url and not re.fullmatch(r'https?://[^\s/?#@]+(?:[/?#]\S*)?', url, re.IGNORECASE):
        problems.append(('VPN_INSTRUCTIONS_URL', 'must be an http:// or https:// URL'))
    return problems
