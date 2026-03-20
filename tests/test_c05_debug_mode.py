"""
C-05 — Debug Mode / Info Disclosure regression tests.

Three leaks, one root cause (DEBUG=True hardcoded):
  1. Werkzeug interactive debugger — Python console on every traceback page.
  2. /api/health echoed SQLALCHEMY_DATABASE_URI (credential in prod).
  3. 500 handler echoed SECRET_KEY[:8] + DB URI when debug was on.

Fix:
  - config.DEBUG defaults False; env opt-in only.
  - app.run() inherits config.DEBUG, binds 127.0.0.1 by default.
  - /api/health returns {status, version} — nothing else.
  - 500 handler returns a constant body; detail goes to server logs.
"""
import os
import pathlib
import subprocess
import sys
import pytest


# ─── DEBUG defaults to False ─────────────────────────────────────────────────

def test_debug_false_when_env_unset():
    """Fresh interpreter, no TASKMANAGER_DEBUG in env → config.DEBUG is False."""
    env = {k: v for k, v in os.environ.items() if k != 'TASKMANAGER_DEBUG'}
    env['TASKMANAGER_SECRET_KEY'] = 'test-key'
    proc = subprocess.run(
        [sys.executable, '-c',
         'import config; import sys; sys.exit(0 if config.DEBUG is False else 1)'],
        env=env,
        cwd=str(pathlib.Path(__file__).parent.parent),
    )
    assert proc.returncode == 0, "config.DEBUG is not False when env unset"


@pytest.mark.parametrize("value,expected", [
    ('1', True), ('true', True), ('TRUE', True), ('yes', True),
    ('0', False), ('false', False), ('', False), ('no', False),
    ('anything-else', False),
])
def test_debug_env_parsing(value, expected):
    env = dict(os.environ)
    env['TASKMANAGER_DEBUG'] = value
    env['TASKMANAGER_SECRET_KEY'] = 'test-key'
    proc = subprocess.run(
        [sys.executable, '-c',
         'import config; print(config.DEBUG)'],
        env=env, capture_output=True, text=True,
        cwd=str(pathlib.Path(__file__).parent.parent),
    )
    assert proc.stdout.strip() == str(expected)


# ─── /api/health: no DB URI, no debug flag ───────────────────────────────────

def test_health_check_does_not_leak_db_uri(client):
    """
    The old body included `str(SQLALCHEMY_DATABASE_URI)`. In production
    that's `postgresql://user:password@host/db` — a credential. The new
    body must be the minimal {status, version} pair.
    """
    resp = client.get('/api/health')
    assert resp.status_code == 200
    body = resp.get_json()

    # Positive: the fields we DO want are present
    assert body.get('status') == 'ok'
    assert 'version' in body

    # Negative: nothing sensitive
    body_str = str(body).lower()
    assert 'sqlite' not in body_str
    assert 'postgresql' not in body_str
    assert 'database' not in body
    assert 'debug' not in body
    assert 'secret' not in body_str


def test_health_check_exact_shape(client):
    """Lock the response shape so new fields trigger a test failure and
    get reviewed before shipping."""
    body = client.get('/api/health').get_json()
    assert set(body.keys()) == {'status', 'version'}


def test_health_check_unauthenticated(client):
    """Health checks must stay public — load balancers hit them without
    credentials. Confirm we didn't accidentally add @login_required."""
    resp = client.get('/api/health')
    assert resp.status_code == 200  # not 302/401


# ─── 500 handler: constant body, no secret material ──────────────────────────

@pytest.fixture
def errorhandler_client(app, client):
    """
    Flask's test client re-raises exceptions by default (so pytest sees
    the traceback). We need the opposite: let the exception reach the
    @app.errorhandler(500) so we can inspect its response body.
    """
    app.config['TESTING'] = False
    app.config['PROPAGATE_EXCEPTIONS'] = False
    yield client
    app.config['TESTING'] = True
    app.config.pop('PROPAGATE_EXCEPTIONS', None)


def test_error_handler_no_secret_leak(app, errorhandler_client):
    """
    Trigger a real 500 and inspect the body. The old handler included
    SECRET_KEY[:8] and the DB URI when app.debug was True. The new one
    must return a fixed string regardless of debug state.

    The /_test/boom-runtime route is registered in conftest.py at import
    time — Flask 2.3 refuses late route registration.
    """
    resp = errorhandler_client.get('/_test/boom-runtime')

    assert resp.status_code == 500
    body = resp.get_json()

    # Fixed body
    assert body == {'error': 'Internal server error'}

    # None of these substrings may appear — they were all in the old body
    body_str = str(resp.data)
    assert 'secret_key' not in body_str.lower()
    assert 'debug_info' not in body_str.lower()
    assert 'sqlite' not in body_str.lower()
    assert 'hunter2' not in body_str  # exception detail not echoed
    assert app.config['SECRET_KEY'][:8] not in body_str


def test_error_handler_body_constant_across_errors(errorhandler_client):
    """Different exception types → byte-identical response body. No oracle
    for distinguishing error classes from outside."""
    r_runtime = errorhandler_client.get('/_test/boom-runtime')
    r_value = errorhandler_client.get('/_test/boom-value')
    r_key = errorhandler_client.get('/_test/boom-key')

    assert r_runtime.status_code == r_value.status_code == r_key.status_code == 500
    assert r_runtime.data == r_value.data == r_key.data


# ─── Source guard: app.run() no longer hardcodes debug=True / 0.0.0.0 ────────

def test_app_run_not_hardcoded_unsafe():
    """
    Parse app.py and find the app.run() call. Assert it does not pass
    debug=True or host='0.0.0.0' as literals. It may pass expressions
    (config lookups, env reads) — that's fine. Only literals are banned.
    """
    import ast
    src = pathlib.Path(__file__).parent.parent / 'app.py'
    tree = ast.parse(src.read_text())

    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'run'):
            continue
        for kw in node.keywords:
            if kw.arg == 'debug' and isinstance(kw.value, ast.Constant):
                assert kw.value.value is not True, \
                    f"app.run(debug=True) literal at line {node.lineno}"
            if kw.arg == 'host' and isinstance(kw.value, ast.Constant):
                assert kw.value.value != '0.0.0.0', \
                    f"app.run(host='0.0.0.0') literal at line {node.lineno}"
