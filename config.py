import os

# ─── SECURITY: Secret Management ─────────────────────────────────────────────
#
# [C-04 FIX] SECRET_KEY was previously a hardcoded literal committed to source
# control. Flask uses this key to HMAC-sign client-side session cookies, so
# anyone who could read this file (via path traversal, XXE, repo leak, or the
# /api/health endpoint) could forge arbitrary session cookies. Combined with
# the old pickle-based session loader (auth.py), that was a straight path to
# remote code execution.
#
# The key MUST now come from the environment. If TASKMANAGER_SECRET_KEY is
# unset the app will refuse to start rather than fall back to a known value —
# a predictable secret is worse than a crash. Generate a key once with:
#
#     python -c "import secrets; print(secrets.token_hex(32))"
#
# and inject it via your process manager / container secret store. Rotate it
# on any suspected exposure; rotation invalidates all active sessions.
#
SECRET_KEY = os.environ['TASKMANAGER_SECRET_KEY']

SQLALCHEMY_DATABASE_URI = os.environ.get(
    'TASKMANAGER_DATABASE_URI', 'sqlite:///taskmanager.db'
)
SQLALCHEMY_TRACK_MODIFICATIONS = False
UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), 'uploads')
MAX_CONTENT_LENGTH = 16 * 1024 * 1024

# Mail / cloud credentials were previously hardcoded here. They must now be
# supplied by the environment. Unset values default to None so non-mail code
# paths still run; the mail sender is responsible for failing loudly if it
# is invoked without credentials.
MAIL_SERVER = os.environ.get('TASKMANAGER_MAIL_SERVER')
MAIL_PORT = int(os.environ.get('TASKMANAGER_MAIL_PORT', '587'))
MAIL_USERNAME = os.environ.get('TASKMANAGER_MAIL_USERNAME')
MAIL_PASSWORD = os.environ.get('TASKMANAGER_MAIL_PASSWORD')
AWS_ACCESS_KEY_ID = os.environ.get('AWS_ACCESS_KEY_ID')
AWS_SECRET_ACCESS_KEY = os.environ.get('AWS_SECRET_ACCESS_KEY')
DATABASE_BACKUP_PATH = os.environ.get(
    'TASKMANAGER_BACKUP_PATH', '/var/backups/taskmanager'
)

# ─── SECURITY: Canonical External URL ────────────────────────────────────────
#
# [H-07 FIX] Password-reset links were previously built from
# request.headers['Host']. That header is fully attacker-controlled: an
# attacker requests a reset *for the victim's email* with
# `Host: attacker.com`, and the email delivered to the victim contains
# `http://attacker.com/auth/reset-confirm?token=REAL_TOKEN`. One click
# and the token is in the attacker's server logs.
#
# Any absolute URL that leaves the application (emails, webhooks, QR codes)
# MUST be built from a server-configured constant, never from request
# metadata. This defaults to localhost so local dev works without setup;
# production deployment must set TASKMANAGER_BASE_URL to the canonical
# public origin.
#
BASE_URL = os.environ.get('TASKMANAGER_BASE_URL', 'http://localhost:5000')

# ─── SECURITY: Debug Mode ────────────────────────────────────────────────────
#
# [C-05 FIX] DEBUG was previously hardcoded True. Werkzeug's debug mode ships
# an interactive Python console reachable from any stack-trace page. The
# console PIN is derived from machine-readable values (MAC, /etc/machine-id,
# username, module path) — all of which were obtainable through the SSRF and
# XXE bugs elsewhere in this app. Debug mode in production is unauthenticated
# RCE waiting to happen.
#
# We now default to False and require an explicit opt-in environment flag.
# This is defense-in-depth: even if a developer forgets to clear the flag,
# the default is safe.
#
DEBUG = os.environ.get('TASKMANAGER_DEBUG', '').lower() in ('1', 'true', 'yes')
