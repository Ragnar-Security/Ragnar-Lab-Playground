"""
Configuration module for Lab Playground
Handles environment variables and Flask configuration
"""

import functools
import os
import logging
import re
from pathlib import Path
from typing import Optional, Tuple
from dotenv import load_dotenv

from . import production_policy as policy

load_dotenv()

logger = logging.getLogger(__name__)
APP_ROOT = Path(__file__).resolve().parent.parent

# Site identity is deployment data. Committed defaults stay neutral so a
# newly cloned playground cannot accidentally present itself as another site.
_templates_path = Path(os.getenv('TEMPLATES_FILE') or 'templates.yaml')
if not _templates_path.is_absolute():
    _templates_path = APP_ROOT / _templates_path
TEMPLATES_FILE = str(_templates_path)
SITE_NAME = os.getenv('SITE_NAME') or 'Lab Playground'
SITE_BRAND_TAG = os.getenv('SITE_BRAND_TAG') or ''
SITE_ORG = os.getenv('SITE_ORG') or ''
# Whom to ask for help: an e-mail address or a short text. Empty: not shown.
SUPPORT_CONTACT = (os.getenv('SUPPORT_CONTACT') or '').strip()
VPN_LOGIN_SERVER = os.getenv('VPN_LOGIN_SERVER') or ''

# How students reach their labs: headscale (the default), external or none.
# The modes are described in app/production_policy.py and
# docs/CLOUD_BACKENDS.md. An unknown value is kept, so validate_config()
# refuses it instead of silently showing another mode's instructions.
VPN_MODE = policy.vpn_mode(os.getenv('VPN_MODE'))
VPN_NAME = (os.getenv('VPN_NAME') or '').strip() or 'the course VPN'
VPN_INSTRUCTIONS_URL = (os.getenv('VPN_INSTRUCTIONS_URL') or '').strip()
# Plain text; the page escapes it, so it can never inject markup.
VPN_INSTRUCTIONS = (os.getenv('VPN_INSTRUCTIONS') or '').strip()



def _env_number(name, default, cast):
    """Read a numeric env var, treating an explicit empty string the same as
    unset. `os.getenv(name, default)` returns the default only when the var
    is *missing*, not when it's set to ''; docker-compose env templates often
    pass '' for unset upstream values, which would otherwise crash
    float('') / int('') at import time."""
    raw = os.getenv(name)
    if raw is None or raw == '':
        return cast(default)
    try:
        return cast(raw)
    except (TypeError, ValueError):
        logger.warning(
            "Invalid %s=%r in environment; falling back to default %r",
            name, raw, default)
        return cast(default)


def _env_bool(name, default):
    """Read a boolean env var; unset or empty means `default`.

    Unrecognised values fall back to the default with a warning rather than
    to False, so a typo in a security switch cannot silently weaken it."""
    raw = os.getenv(name)
    if not (raw or '').strip():
        return default
    value = policy.parse_bool(raw)
    if value is None:
        logger.warning("Invalid %s=%r in environment; falling back to default %r",
                       name, raw, default)
        return default
    return value


def is_production():
    """Anything but an explicit development or testing FLASK_ENV is production.

    The one production check: config-class selection below and
    scripts/init_db.py's bootstrap admin guard use it too, so an unset or
    misspelled FLASK_ENV gets the strict checks everywhere."""
    return policy.is_production_env(os.getenv('FLASK_ENV'))


# ============ PROXMOX API CONFIGURATION ============
PROXMOX_HOST = os.getenv('PROXMOX_HOST', '')
PROXMOX_USER = os.getenv('PROXMOX_USER', 'root@pam')
PROXMOX_PASSWORD = os.getenv('PROXMOX_PASSWORD', '')
PROXMOX_TOKEN_ID = os.getenv('PROXMOX_TOKEN_ID', '')
PROXMOX_TOKEN_SECRET = os.getenv('PROXMOX_TOKEN_SECRET', '')
# Credentials travel on every API call, so verification is on unless the
# operator turns it off. A self-signed cluster should prefer
# PROXMOX_CA_BUNDLE (a PEM path) over disabling verification.
PROXMOX_VERIFY_SSL = _env_bool('PROXMOX_VERIFY_SSL', True)
PROXMOX_CA_BUNDLE = (os.getenv('PROXMOX_CA_BUNDLE') or '').strip()


def proxmox_tls_verify():
    """The `verify_ssl` value for ProxmoxAPI: False, True, or a CA bundle path
    (proxmoxer hands it to requests' `verify`, which accepts all three)."""
    if not PROXMOX_VERIFY_SSL:
        return False
    return PROXMOX_CA_BUNDLE or True


# ============ NODE SELECTION CONFIGURATION ============
ENABLE_LOAD_BALANCING = os.getenv('ENABLE_LOAD_BALANCING', 'false').lower() == 'true'
FIXED_NODE = os.getenv('FIXED_NODE', '')
CPU_THRESHOLD = _env_number('CPU_THRESHOLD', '80.0', float)
MEMORY_THRESHOLD = _env_number('MEMORY_THRESHOLD', '85.0', float)

# ============ VM BACKENDS ============
# Which VM backends this portal places labs on, as a comma list. Unset or
# empty keeps the Proxmox-only behaviour every existing site runs. Only the
# enabled backends' settings below are required (validate_config()).
KNOWN_BACKENDS = ('proxmox', 'aws', 'gcp')
CLOUD_BACKENDS = ('aws', 'gcp')
# One line shown on every lab card of that backend, for sites where the way in
# differs (another VPN route, another jump host). Unset shows nothing.
ACCESS_NOTES = {name: (os.getenv(f'ACCESS_NOTE_{name.upper()}') or '').strip()
                for name in KNOWN_BACKENDS}


def _parse_enabled_backends(raw):
    """Lower-case unique names in declaration order; unset or empty means
    ('proxmox',). Unknown names and a list of nothing (',') are kept, not
    dropped, so validate_config() can refuse them instead of silently
    running a different set than the operator wrote."""
    if raw is None or not raw.strip():
        return ('proxmox',)
    names = []
    for part in raw.split(','):
        name = part.strip().lower()
        if name not in names:
            names.append(name)
    return tuple(names)


def _env_text(name, default=''):
    """A string env var, stripped; unset or empty means `default`."""
    return (os.getenv(name) or '').strip() or default


def _env_optional_int(name):
    """An integer env var with no default: None when unset, empty or not an
    integer, so validate_config() can say it is required."""
    try:
        return int(_env_text(name))
    except ValueError:
        return None


# Proxmox bridge for every lab NIC. Only a staging portal on an isolated
# bridge changes it. The value is spliced into Proxmox netN strings, where a
# comma would add options, so _backend_errors refuses anything that is not
# an interface name (a letter, then at most 14 more: IFNAMSIZ is 16).
LAB_BRIDGE = _env_text('LAB_BRIDGE', 'vmbr0')
_LAB_BRIDGE_PATTERN = re.compile(r'[A-Za-z][A-Za-z0-9_.-]{0,14}')

_VMID_RANGE_PATTERN = re.compile(r'([0-9]+)-([0-9]+)')
_VMID_LOWEST, _VMID_HIGHEST = 100, 999999999


def parse_vmid_range(text: str) -> Optional[Tuple[int, int]]:
    """'<min>-<max>' as (min, max); blank means no range (None).

    Raises ValueError unless 100 <= min <= max <= 999999999, the VMIDs
    Proxmox accepts."""
    text = (text or '').strip()
    if not text:
        return None
    match = _VMID_RANGE_PATTERN.fullmatch(text)
    low, high = (int(match.group(1)), int(match.group(2))) if match else (0, -1)
    if not _VMID_LOWEST <= low <= high <= _VMID_HIGHEST:
        raise ValueError(f"VMID_RANGE {text!r} must be <min>-<max> with "
                         f"{_VMID_LOWEST} <= min <= max <= {_VMID_HIGHEST}")
    return low, high


# The VMIDs this portal allocates from; None (unset) means above the
# cluster's highest VMID, as always. An invalid value is kept as an error
# for validate_config() and get_next_available_vmid(), never ignored.
try:
    VMID_RANGE = parse_vmid_range(_env_text('VMID_RANGE'))
    VMID_RANGE_ERROR = None
except ValueError as _vmid_range_error:
    VMID_RANGE, VMID_RANGE_ERROR = None, str(_vmid_range_error)


ENABLED_BACKENDS = _parse_enabled_backends(os.getenv('ENABLED_BACKENDS'))
# Ownership tag on every cloud resource this portal creates; the cloud
# sweepers only ever touch resources carrying their own site's tag.
LAB_SITE_ID = _env_text('LAB_SITE_ID')
_LAB_SITE_ID_PATTERN = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,18}[a-z0-9])?')

AWS_REGION = _env_text('AWS_REGION')
AWS_AVAILABILITY_ZONE = _env_text('AWS_AVAILABILITY_ZONE')
AWS_LAB_VPC_ID = _env_text('AWS_LAB_VPC_ID')
AWS_LAB_CIDR = _env_text('AWS_LAB_CIDR', '172.20.0.0/16')
# Empty means no router: the VPN reaches the lab VPC through routing the
# portal does not manage (AWS Client VPN, site-to-site, an internal link),
# so the portal never starts, stops or waits for one.
AWS_ROUTER_INSTANCE_ID = _env_text('AWS_ROUTER_INSTANCE_ID')
# The networks students reach AWS labs from: each deployment's security
# group admits all traffic to and from exactly these and itself. Empty means
# the tailnet (TAILNET_CIDR), which only VPN_MODE=headscale may rely on.
AWS_CLIENT_CIDRS = _env_text('AWS_CLIENT_CIDRS')
AWS_MAX_VMS = _env_optional_int('AWS_MAX_VMS')
AWS_ROUTER_IDLE_MINUTES = _env_number('AWS_ROUTER_IDLE_MINUTES', 30, int)
AWS_LAUNCH_TIMEOUT_SECONDS = _env_number('AWS_LAUNCH_TIMEOUT_SECONDS', 600, int)
AWS_TERMINATE_TIMEOUT_SECONDS = _env_number('AWS_TERMINATE_TIMEOUT_SECONDS', 600, int)

GCP_PROJECT = _env_text('GCP_PROJECT')
GCP_REGION = _env_text('GCP_REGION')
GCP_ZONE = _env_text('GCP_ZONE')
GCP_NETWORK = _env_text('GCP_NETWORK')
GCP_LAB_CIDR = _env_text('GCP_LAB_CIDR', '172.21.0.0/16')
# Empty means no router, as for AWS_ROUTER_INSTANCE_ID.
GCP_ROUTER_INSTANCE = _env_text('GCP_ROUTER_INSTANCE')
GCP_MAX_VMS = _env_optional_int('GCP_MAX_VMS')
GCP_ROUTER_IDLE_MINUTES = _env_number('GCP_ROUTER_IDLE_MINUTES', 30, int)
GCP_OPERATION_TIMEOUT_SECONDS = _env_number('GCP_OPERATION_TIMEOUT_SECONDS', 600, int)

# Settings each enabled cloud cannot place a VM without; the cap is checked
# separately because it must also be positive. The routers are optional.
_CLOUD_REQUIRED = {
    'aws': ('AWS_REGION', 'AWS_AVAILABILITY_ZONE', 'AWS_LAB_VPC_ID'),
    'gcp': ('GCP_PROJECT', 'GCP_REGION', 'GCP_ZONE', 'GCP_NETWORK'),
}


def aws_client_cidrs():
    """The networks AWS lab security groups admit, parsed and normalized.
    Unset is the tailnet, but only under VPN_MODE=headscale: under any other
    mode it raises ValueError rather than fall back to a range nobody uses.
    validate_config() refuses the same values at startup."""
    from app.backends.network_slots import TAILNET_CIDR, parse_client_cidrs
    if AWS_CLIENT_CIDRS:
        try:
            return parse_client_cidrs(AWS_CLIENT_CIDRS)
        except ValueError as error:
            raise ValueError(f"AWS_CLIENT_CIDRS {error}") from None
    if VPN_MODE != 'headscale':
        raise ValueError(f"AWS_CLIENT_CIDRS is required when VPN_MODE={VPN_MODE}")
    return (TAILNET_CIDR,)


# ============ VLAN LAYOUT ============
# Every VLAN pool and address derives from VLAN_BANDS: the students' entry
# and internal pairs, the group pools, the roster cap and the jumpbox's
# subnets (docs/JUMPBOX.md). The default lives in scripts/jumpbox_netgen.py,
# which also runs alone on the jumpbox, so the two cannot drift apart.
@functools.lru_cache(maxsize=None)
def jumpbox_netgen():
    """scripts/jumpbox_netgen.py, loaded once by path. The portal takes the
    default bands, the lab MACs and the lab-hosts render from the module the
    jumpbox runs, so what the portal writes and what the jumpbox serves agree."""
    import importlib.util
    path = APP_ROOT / 'scripts' / 'jumpbox_netgen.py'
    spec = importlib.util.spec_from_file_location('_jumpbox_netgen', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DEFAULT_VLAN_BANDS = jumpbox_netgen().DEFAULT_BANDS
VLAN_BANDS = _env_text('VLAN_BANDS', DEFAULT_VLAN_BANDS)
# Settings VLAN_BANDS replaced. A value left in the environment is reported
# at startup, because it no longer changes anything.
REMOVED_VLAN_SETTINGS = ('JUMPBOX_VLAN_BANDS', 'GROUP_ENTRY_VLAN_MIN', 'GROUP_ENTRY_VLAN_MAX',
                         'GROUP_INTERNAL_VLAN_MIN', 'GROUP_INTERNAL_VLAN_MAX')
# Host numbers ("10-29") a lab machine may fix on its internal network, and
# the hosts a lab may name as its DNS server. Empty turns fixed addresses and
# lab DNS off. The same value as LAB_FIXED_HOSTS in scripts/site.env; labs use
# it only once scripts/accept_lab_network.py has recorded the jumpbox's render.
LAB_FIXED_HOSTS = _env_text('LAB_FIXED_HOSTS')


def _lab_fixed_hosts_errors():
    try:
        jumpbox_netgen().parse_fixed_hosts(LAB_FIXED_HOSTS, dhcp_start=None)
    except ValueError as error:
        return [str(error)]
    return []


def vlan_layout():
    """The parsed VLAN_BANDS; ValueError when validate_config() would refuse it."""
    from app.backends.network_slots import parse_vlan_layout
    return parse_vlan_layout(VLAN_BANDS)


def _vlan_layout_errors(enabled):
    """Why VLAN_BANDS cannot serve this portal, or [] when it can."""
    from app.backends.network_slots import SLOT_MAX
    try:
        layout = vlan_layout()
    except ValueError as error:
        return [f"VLAN_BANDS {error}"]
    clouds = [name for name in enabled if name in CLOUD_BACKENDS]
    if clouds and layout.highest_tag > SLOT_MAX:
        return [f"VLAN_BANDS reaches VLAN {layout.highest_tag}, past cloud network slot "
                f"{SLOT_MAX}: {', '.join(clouds)} gives each VLAN tag its own slot subnet "
                f"and has none above slot {SLOT_MAX}"]
    return []


# ============ ORPHAN REAPER CONFIGURATION ============
# A fallback for clones whose VMRecord was never committed because the app
# stopped mid-deploy. The grace window is deliberately long so an in-flight
# deployment can recover before this independent sweeper may act.
ORPHAN_REAPER_ENABLED = (os.environ.get('ORPHAN_REAPER_ENABLED') or 'true').lower() == 'true'
ORPHAN_REAPER_DRY_RUN = (os.environ.get('ORPHAN_REAPER_DRY_RUN') or 'false').lower() == 'true'
ORPHAN_REAPER_GRACE_MINUTES = _env_number('ORPHAN_REAPER_GRACE_MINUTES', 60, int)
# A sweep runs inline in the expiry loop, after that loop's expiry pass. One
# hung guest can cost 60 s (stop) + 120 s (delete), so a backlog would hold
# up the next expiry pass. A sweep starts no new guest once it has run
# MAX_PASS_SECONDS or acted on MAX_PASS_GUESTS; the rest wait for the next
# sweep. Worst-case sweep length: MAX_PASS_SECONDS + 180 s.
ORPHAN_REAPER_MAX_PASS_SECONDS = _env_number('ORPHAN_REAPER_MAX_PASS_SECONDS', 120, int)
ORPHAN_REAPER_MAX_PASS_GUESTS = _env_number('ORPHAN_REAPER_MAX_PASS_GUESTS', 10, int)

# ============ ALERT OUTBOX CONFIGURATION ============
# Alert delivery runs inline in the expiry loop, after expiry and reconcile.
# A pass starts no new alert once it has run MAX_PASS_SECONDS or attempted
# MAX_PASS_ALERTS; the rest stay due, attempts unchanged, for the next pass.
# One alert can still take its own channels' timeouts (email 10 s per SMTP
# step, webhook 10 s) past the budget.
ALERT_DISPATCH_MAX_PASS_SECONDS = _env_number('ALERT_DISPATCH_MAX_PASS_SECONDS', 20, int)
ALERT_DISPATCH_MAX_PASS_ALERTS = _env_number('ALERT_DISPATCH_MAX_PASS_ALERTS', 50, int)

# ============ VM LIFECYCLE LOCKS ============
# Off (default): vm_lifecycle_lock is a process lock, which excludes every
# other holder while gunicorn runs one worker. On: each holder also takes
# MySQL GET_LOCK on a second pool connection, so workers exclude each other.
# MUST be true before running more than one worker; otherwise two workers
# can stop, delete or retire the same VMID at once.
DISTRIBUTED_VM_LOCKS = (os.environ.get('DISTRIBUTED_VM_LOCKS') or 'false').lower() == 'true'


def untracked_survivors_file():
    """Append-only JSONL of failed-deploy survivors whose VMRecord could not be
    committed. It must live on persistent storage; the default is the
    bind-mounted data/ directory. Read per call so tests can redirect it."""
    path = Path(os.getenv('UNTRACKED_SURVIVORS_FILE')
                or 'data/untracked-survivors.jsonl')
    if not path.is_absolute():
        path = APP_ROOT / path
    return str(path)


# ============ DATABASE CONFIGURATION ============
DATABASE_URL = os.getenv('DATABASE_URL', 'sqlite:///instance/app.db')


# --- King of the Hill defaults ---------------------------------------------
KOTH_DEFAULT_SCAN_INTERVAL_SEC = _env_number('KOTH_DEFAULT_SCAN_INTERVAL_SEC', 12, int)
KOTH_DEFAULT_CLAIM_COOLDOWN_SEC = _env_number('KOTH_DEFAULT_CLAIM_COOLDOWN_SEC', 30, int)
KOTH_DEFAULT_BOX_OWNERSHIP_SCORE = _env_number('KOTH_DEFAULT_BOX_OWNERSHIP_SCORE', 1, float)
KOTH_DEFAULT_PORT_OPEN_SCORE = _env_number('KOTH_DEFAULT_PORT_OPEN_SCORE', 3, float)
KOTH_DEFAULT_EXP_SCORING = (os.environ.get('KOTH_DEFAULT_EXP_SCORING') or 'true').lower() == 'true'
KOTH_DEFAULT_EXP_VAL = _env_number('KOTH_DEFAULT_EXP_VAL', 60, int)
# How new games capture box ownership. 'file' = Proxmox guest-agent read
# of the claim file: one HTTPS API call per box per tick. 'beacon' = read
# the token off a TCP listener the team runs: one extra local connect per
# box per tick, in the same bounded fan-out as the service probes, and
# zero Proxmox API calls. 'both' = beacon first, file as fallback. 'both'
# is the default for NEW games so Linux boxes get the cheap path while
# the Windows templates keep the file. Existing rows keep whatever is in
# the column — see KothGame.claim_mode.
KOTH_DEFAULT_CLAIM_MODE = (os.environ.get('KOTH_DEFAULT_CLAIM_MODE') or 'both').lower()
KOTH_DEFAULT_CLAIM_PORT = _env_number('KOTH_DEFAULT_CLAIM_PORT', 31337, int)
KOTH_CLAIM_MODES = ('file', 'beacon', 'both')
# Wall-clock seconds between KothScoreSnapshot history rows. The live
# scoreboard reads KothTeam.score, so nothing on a request path depends on
# this; it only bounds how fast the history table grows (a full class on a
# 12s tick writes one row per team per tick, tens of thousands per game).
KOTH_SNAPSHOT_INTERVAL_SEC = _env_number('KOTH_SNAPSHOT_INTERVAL_SEC', 60, int)
# Seconds between an open scoreboard stream's checks of its session (logout,
# password change, disabled or deleted account) and of its game. Every open
# tab wakes on the same publish, so checking on every frame took one pooled
# DB connection per open tab per tick, all at the same moment. A stream ends
# within this many seconds of its session being revoked or its game ending
# (at once when the game ends through the end button or its timer).
KOTH_STREAM_REVALIDATE_SEC = _env_number('KOTH_STREAM_REVALIDATE_SEC', 60, float)
# Per-team color palette. Index = team selection order. Limits the
# maximum number of teams per game (UNIQUE(game_id, color) on koth_teams
# enforces no reuse within a game). 24 entries cover a large classroom
# with spare slots. All chosen to be visually distinct on the brutalist
# dark theme (#0a0a0c bg) and to avoid the amber UI accent (#ffb000).
# First 8 names are unchanged from the original palette so existing data
# and tests stay valid.
KOTH_TEAM_COLORS = [
    "red", "blue", "green", "orange", "purple", "yellow", "cyan", "magenta",
    "deeppink", "lime", "mediumslateblue", "coral",
    "teal", "tomato", "skyblue", "violet",
    "springgreen", "crimson", "turquoise", "salmon",
    "plum", "seagreen", "dodgerblue", "orchid",
]


def get_koth_defaults():
    return {
        "scan_interval_sec": KOTH_DEFAULT_SCAN_INTERVAL_SEC,
        "claim_cooldown_sec": KOTH_DEFAULT_CLAIM_COOLDOWN_SEC,
        "claim_mode": (KOTH_DEFAULT_CLAIM_MODE
                       if KOTH_DEFAULT_CLAIM_MODE in KOTH_CLAIM_MODES else 'both'),
        "claim_port": KOTH_DEFAULT_CLAIM_PORT,
        "box_ownership_score": KOTH_DEFAULT_BOX_OWNERSHIP_SCORE,
        "port_open_score": KOTH_DEFAULT_PORT_OPEN_SCORE,
        "exp_scoring": KOTH_DEFAULT_EXP_SCORING,
        "exp_val": KOTH_DEFAULT_EXP_VAL,
    }


def _reset_token_ttl_minutes():
    """Lifetime of an admin-issued reset link. A zero or negative value would
    mint links that are dead on arrival, so it falls back to the default."""
    default = 60
    minutes = _env_number('PASSWORD_RESET_TOKEN_TTL_MINUTES', default, int)
    if minutes < 1:
        logger.warning("PASSWORD_RESET_TOKEN_TTL_MINUTES=%r must be at least 1; using %r",
                       minutes, default)
        return default
    return minutes


# ============ FLASK CONFIGURATION ============
class Config:
    """Base Flask configuration"""
    DEBUG = False
    TESTING = False
    SQLALCHEMY_DATABASE_URI = DATABASE_URL
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    JSON_SORT_KEYS = False
    SITE_NAME = SITE_NAME
    SITE_BRAND_TAG = SITE_BRAND_TAG
    SITE_ORG = SITE_ORG
    SUPPORT_CONTACT = SUPPORT_CONTACT
    VPN_LOGIN_SERVER = VPN_LOGIN_SERVER
    VPN_MODE = VPN_MODE
    VPN_NAME = VPN_NAME
    VPN_INSTRUCTIONS_URL = VPN_INSTRUCTIONS_URL
    VPN_INSTRUCTIONS = VPN_INSTRUCTIONS
    # The roster SIS ID is the only proof of identity a self-service reset
    # asks for, on top of the login ID. Off unless the operator opts in:
    # sites that consider that ID guessable or widely known leave it off and
    # reset passwords through an administrator instead.
    SELF_SERVICE_PASSWORD_RESET = _env_bool('SELF_SERVICE_PASSWORD_RESET', False)
    PASSWORD_RESET_TOKEN_TTL_MINUTES = _reset_token_ttl_minutes()

# A database error must never print its bound parameters: they include the
# students' pre-auth keys and password hashes.
HIDE_PARAMETERS = {'hide_parameters': True}


# Seconds that one statement may take on MySQL before its connection is given
# up, so that a server that hangs cannot hold a request or a launch for ever.
# Longer than InnoDB waits for a lock by default (50).
MYSQL_LIMITS = {'connect_timeout': 10, 'read_timeout': 75, 'write_timeout': 75}


class DevelopmentConfig(Config):
    """Development configuration"""
    DEBUG = True
    SQLALCHEMY_ENGINE_OPTIONS = dict(HIDE_PARAMETERS)

class ProductionConfig(Config):
    """Production configuration"""
    DEBUG = False
    # Sized for a full classroom with everyone connected at once: every
    # team, multiple tabs each, plus admin/SSE/normal HTTP. The default pool
    # (5 + 10) once caused a burst of 503/500s: every KOTH SSE client
    # parked a connection. Pair with the explicit db.session.remove() in
    # the SSE handler so this headroom isn't burned by the same bug.
    #
    # MySQL 8's default max_connections is 151; docker-compose.prod.yml
    # raises it to 300. Each lifecycle-lock holder keeps its session
    # connection checked out through the Proxmox stop and delete (up to
    # ~180 s), and with DISTRIBUTED_VM_LOCKS a second one for GET_LOCK. A
    # class-wide destroy wave of 45 students plus the expiry thread is then
    # 2 * 46 = 92 connections, plus about 45 lists of labs that also hold
    # one across Proxmox calls: ~137. 50 + 100 = 150 covers it; one worker
    # at a full pool leaves 150 of MySQL's 300 for migrations, mysqldump and
    # a shell, and two workers at a full pool still fit (300). With the flag
    # off the same wave needs ~92. tests/test_cross_worker_coordination.py
    # holds this budget. pool_pre_ping recycles connections the server
    # closed (wait_timeout).
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_size': 50,
        # With the 3 connections that lab_jobs.py keeps for itself, two portals
        # (an old one that is shutting down) stay below MySQL's 300.
        'max_overflow': 97,
        'pool_pre_ping': True,
        'pool_recycle': 3600,
        'pool_timeout': 10,
        'connect_args': MYSQL_LIMITS if DATABASE_URL.startswith('mysql') else {},
        **HIDE_PARAMETERS,
    }

class TestingConfig(Config):
    """Testing configuration"""
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'

# Select config based on environment, by the same rule as is_production().
FLASK_ENV = policy.normalized_flask_env(os.getenv('FLASK_ENV'))
if FLASK_ENV == 'development':
    config = DevelopmentConfig
elif FLASK_ENV == 'testing':
    config = TestingConfig
else:
    config = ProductionConfig


def session_cookie_settings():
    """Session cookie attributes, read when the app is created.

    Production sits behind TLS (Caddy), so its cookie is Secure by default.
    Development and the integration stack serve plain HTTP, where a Secure
    cookie would never be sent back and nobody could stay logged in."""
    raw_samesite = (os.getenv('SESSION_COOKIE_SAMESITE') or 'Lax').strip()
    samesite = policy.samesite_value(raw_samesite)
    if samesite is None:
        # Werkzeug would raise on every login instead; fail at startup.
        raise ValueError(
            f"SESSION_COOKIE_SAMESITE must be Lax, Strict or None, not {raw_samesite!r}")
    return {
        'SESSION_COOKIE_SECURE': _env_bool('SESSION_COOKIE_SECURE', is_production()),
        'SESSION_COOKIE_HTTPONLY': _env_bool('SESSION_COOKIE_HTTPONLY', True),
        'SESSION_COOKIE_SAMESITE': samesite,
        'PERMANENT_SESSION_LIFETIME': _env_number('PERMANENT_SESSION_LIFETIME', 7200, int),
    }


def trusted_proxy_hops():
    """How many reverse proxies in front of the app append X-Forwarded-For.

    Zero (the default) ignores the header, which any client can forge.
    docker-compose.prod.yml sets 1 because every request there arrives
    through Caddy; without it each client looks like the Caddy container."""
    return max(_env_number('TRUSTED_PROXY_HOPS', 0, int), 0)


def _database_url_password():
    """Password embedded in DATABASE_URL, or None for passwordless backends."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError
    try:
        url = make_url(DATABASE_URL)
    except ArgumentError:
        return None  # SQLAlchemy reports the malformed URL itself at first use.
    if url.get_backend_name() == 'sqlite':
        return None
    return url.password or ''


def _production_secret_errors():
    errors = []
    problem = policy.secret_key_problem(os.getenv('SECRET_KEY'))
    if problem:
        errors.append(f"SECRET_KEY {problem}")
    db_password = _database_url_password()
    if db_password is not None and policy.db_password_problem(db_password):
        errors.append("DATABASE_URL uses an empty or published example database password")
    mysql_password = os.getenv('MYSQL_PASSWORD')
    if mysql_password is not None:
        problem = policy.db_password_problem(mysql_password)
        if problem:
            errors.append(f"MYSQL_PASSWORD {problem}")
    return errors


def _validate_configured_lab_cidrs(enabled, validate_lab_cidr):
    """Validate each enabled cloud's lab base against the reserved ranges
    (the tailnet only while VPN_MODE=headscale), AWS's client networks and
    the other enabled clouds' bases; a disabled cloud's base is never
    allocated, so it is not checked."""
    bases = {'aws': AWS_LAB_CIDR, 'gcp': GCP_LAB_CIDR}
    clouds = [name for name in enabled if name in CLOUD_BACKENDS]
    for name in clouds:
        others = {other: bases[other] for other in clouds if other != name}
        clients = aws_client_cidrs() if name == 'aws' else ()
        validate_lab_cidr(name, bases[name], others=others,
                          tailnet=VPN_MODE == 'headscale', clients=clients)


def _backend_errors(enabled):
    """Missing or invalid settings of the enabled backends only."""
    errors = []
    # Every backend allocates VMIDs from one namespace.
    if VMID_RANGE_ERROR:
        errors.append(VMID_RANGE_ERROR)
    if 'proxmox' in enabled:
        if not PROXMOX_HOST:
            errors.append("PROXMOX_HOST is not set")
        token_problems = policy.proxmox_token_problems(
            PROXMOX_USER, PROXMOX_TOKEN_ID, PROXMOX_TOKEN_SECRET, is_production())
        errors += [f"{key} {problem}" for key, problem in token_problems]
        # Half a token is reported above; it is not a missing configuration.
        has_token = PROXMOX_TOKEN_ID or PROXMOX_TOKEN_SECRET
        if not has_token and not PROXMOX_PASSWORD:
            errors.append("No Proxmox authentication configured. Set either PROXMOX_TOKEN_ID/PROXMOX_TOKEN_SECRET or PROXMOX_PASSWORD")
        # Cloud admission reserves capacity under node='aws'/'gcp', and node
        # reservations are summed by node name, so a Proxmox node with that
        # name would lose capacity to cloud VMs.
        if FIXED_NODE.strip().lower() in CLOUD_BACKENDS:
            errors.append(f"FIXED_NODE {FIXED_NODE!r} is a cloud backend name; "
                          "Proxmox nodes named aws or gcp are unsupported")
        if not _LAB_BRIDGE_PATTERN.fullmatch(LAB_BRIDGE):
            errors.append(f"LAB_BRIDGE {LAB_BRIDGE!r} must be a bridge interface name: "
                          "a letter, then at most 14 letters, digits, '_', '.' or '-'")
    clouds = [name for name in enabled if name in CLOUD_BACKENDS]
    if clouds:
        if not LAB_SITE_ID:
            errors.append(f"LAB_SITE_ID is required when {', '.join(clouds)} is enabled")
        elif not _LAB_SITE_ID_PATTERN.fullmatch(LAB_SITE_ID):
            errors.append(f"LAB_SITE_ID {LAB_SITE_ID!r} must be 1-20 characters of "
                          "a-z, 0-9 and '-', not starting or ending with '-'")
    for name in clouds:
        if name == 'aws':
            try:
                aws_client_cidrs()
            except ValueError as error:
                errors.append(str(error))
        for key in _CLOUD_REQUIRED[name]:
            if not globals()[key]:
                errors.append(f"{key} is required when {name} is enabled")
        cap_key = f'{name.upper()}_MAX_VMS'
        cap = globals()[cap_key]
        if cap is None or cap < 1:
            errors.append(f"{cap_key} must be a positive integer when {name} is enabled")
    return errors


def validate_config():
    """
    Validate critical configuration on startup.
    Raises ValueError for fatal misconfigurations, logs warnings for non-fatal issues.
    Only the enabled backends' settings are required.
    """
    unknown = [name for name in ENABLED_BACKENDS if name and name not in KNOWN_BACKENDS]
    if unknown:
        raise ValueError(f"ENABLED_BACKENDS names unknown backend(s) {', '.join(unknown)}; "
                         f"known: {', '.join(KNOWN_BACKENDS)}")
    if '' in ENABLED_BACKENDS:
        raise ValueError("ENABLED_BACKENDS contains an empty name; "
                         f"list some of {', '.join(KNOWN_BACKENDS)}, comma-separated")

    errors = [f"{key} {problem}" for key, problem in policy.vpn_problems(
        VPN_MODE, VPN_INSTRUCTIONS_URL, VPN_INSTRUCTIONS)]
    errors += _backend_errors(ENABLED_BACKENDS)
    errors += _vlan_layout_errors(ENABLED_BACKENDS)
    errors += _lab_fixed_hosts_errors()
    if errors:
        raise ValueError("Configuration errors:\n  - " + "\n  - ".join(errors))
    for name in REMOVED_VLAN_SETTINGS:
        if _env_text(name):
            logger.warning("%s is set but no longer read: VLAN_BANDS now defines every VLAN "
                           "pool. Express the layout in VLAN_BANDS and delete %s.", name, name)

    # Imported here, not at module top: the backends package must be
    # importable while this module is still initialising.
    from app.backends.network_slots import validate_lab_cidr
    _validate_configured_lab_cidrs(ENABLED_BACKENDS, validate_lab_cidr)

    if 'proxmox' in ENABLED_BACKENDS:
        if PROXMOX_VERIFY_SSL and PROXMOX_CA_BUNDLE:
            problem = policy.ca_bundle_problem(PROXMOX_CA_BUNDLE)
            if problem:
                raise ValueError(f"PROXMOX_CA_BUNDLE={PROXMOX_CA_BUNDLE!r} {problem}")
        if not PROXMOX_VERIFY_SSL:
            logger.warning(
                "PROXMOX_VERIFY_SSL=false: the Proxmox API certificate is not verified, so a "
                "network attacker can capture the API credentials. Prefer PROXMOX_CA_BUNDLE.")

    if is_production():
        secret_errors = _production_secret_errors()
        if secret_errors:
            raise ValueError("Refusing to start in production:\n  - " + "\n  - ".join(secret_errors))
        return

    if not (os.getenv('SECRET_KEY') or '').strip():
        logger.warning("SECRET_KEY is not set. A random key will be generated (sessions won't persist across restarts)")
    db_password = _database_url_password()
    if db_password is not None and policy.db_password_problem(db_password):
        logger.warning("DATABASE_URL uses a published example password; production refuses to start with it")
