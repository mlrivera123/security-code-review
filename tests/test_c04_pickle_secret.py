"""
C-04 — Insecure Deserialization (pickle) + Hardcoded Secret regression tests.

Two flaws chained into RCE:
  1. SECRET_KEY was a hardcoded literal in config.py. Anyone who read that
     file (path traversal, XXE, repo leak) could sign arbitrary Flask
     session cookies.
  2. load_user_session() called pickle.loads() on session['user_data'].
     A forged cookie carrying a __reduce__ gadget = code execution.

Fix:
  - config.py now reads SECRET_KEY from os.environ with NO fallback —
    the process dies at import time if unset.
  - auth.py stores/loads a plain dict; pickle module is not imported.
  - Legacy base64-pickle strings in old cookies fail the isinstance(dict)
    check and return None — fail closed.
"""
import ast
import base64
import os
import pathlib
import pickle
import subprocess
import sys
import pytest


# ─── config.py: SECRET_KEY must come from environment, no fallback ───────────

def test_missing_secret_key_kills_import():
    """
    Launch a fresh interpreter with TASKMANAGER_SECRET_KEY stripped from
    the env. Importing config must raise KeyError — we would rather crash
    loudly at boot than run with a predictable secret.
    """
    env = {k: v for k, v in os.environ.items()
           if k != 'TASKMANAGER_SECRET_KEY'}
    proc = subprocess.run(
        [sys.executable, '-c', 'import config'],
        env=env,
        capture_output=True, text=True,
        cwd=str(pathlib.Path(__file__).parent.parent),
    )
    assert proc.returncode != 0
    assert 'KeyError' in proc.stderr
    assert 'TASKMANAGER_SECRET_KEY' in proc.stderr


def test_no_hardcoded_secrets_in_config_source():
    """
    Parse config.py and assert no string literal over 16 chars is assigned
    to a name containing KEY/SECRET/PASSWORD/TOKEN. Catches a future
    revert to hardcoded values. (16-char threshold filters out format
    strings like 'TASKMANAGER_SECRET_KEY' env-var names, which are fine.)
    """
    src = pathlib.Path(__file__).parent.parent / 'config.py'
    tree = ast.parse(src.read_text())
    sensitive = ('KEY', 'SECRET', 'PASSWORD', 'TOKEN')

    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if not any(s in target.id.upper() for s in sensitive):
                continue
            # It's a sensitive name. The RHS must NOT be a string literal.
            if (isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                    and len(node.value.value) > 16):
                pytest.fail(
                    f"config.py:{node.lineno} assigns a string literal "
                    f"to {target.id}: {node.value.value!r}"
                )


# ─── auth.py: pickle is gone ─────────────────────────────────────────────────

def test_pickle_not_imported_in_auth():
    """The module must not import pickle at all. If it's not imported,
    pickle.loads cannot be reached."""
    src = pathlib.Path(__file__).parent.parent / 'auth.py'
    tree = ast.parse(src.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != 'pickle', \
                    f"auth.py imports pickle at line {node.lineno}"
        if isinstance(node, ast.ImportFrom):
            assert node.module != 'pickle', \
                f"auth.py imports from pickle at line {node.lineno}"


def test_pickle_not_imported_in_app():
    """Same for app.py — neither the source nor the sink file should
    reference pickle."""
    src = pathlib.Path(__file__).parent.parent / 'app.py'
    tree = ast.parse(src.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != 'pickle'
        if isinstance(node, ast.ImportFrom):
            assert node.module != 'pickle'


# ─── Functional: save/load round-trips a dict, rejects everything else ───────

def test_save_load_session_roundtrip(app):
    """Normal use: dict goes in, same dict comes out. No pickle in between."""
    from auth import save_user_session, load_user_session
    with app.test_request_context('/'):
        from flask import session
        save_user_session({'id': 42, 'username': 'alice', 'role': 'user'})
        # Stored as a plain dict — Flask's own JSON serializer handles it
        assert isinstance(session['user_data'], dict)
        assert load_user_session() == {'id': 42, 'username': 'alice',
                                        'role': 'user'}


def test_save_rejects_non_dict(app):
    """The new save function refuses anything that isn't a plain dict.
    Prevents accidentally storing an ORM object (unpicklable, huge) or a
    list (shape surprise for callers)."""
    from auth import save_user_session
    with app.test_request_context('/'):
        for bad in ['string', ['list'], 42, None, ('tuple',)]:
            with pytest.raises(TypeError):
                save_user_session(bad)


def test_legacy_pickled_payload_ignored(app):
    """
    Critical fail-closed check. A session cookie minted by the OLD code
    carries session['user_data'] as a base64 string. The new loader sees
    a str, not a dict, and returns None. No pickle.loads is ever called.
    """
    from auth import load_user_session
    # Simulate what the old save_user_session produced
    old_payload = base64.b64encode(
        pickle.dumps({'id': 1, 'username': 'legacy'})
    ).decode('utf-8')

    with app.test_request_context('/'):
        from flask import session
        session['user_data'] = old_payload  # a string
        assert load_user_session() is None  # NOT the dict inside the pickle


def test_malicious_pickle_payload_ignored(app):
    """
    The actual exploit: a pickle with a __reduce__ gadget. Under the old
    code, pickle.loads() would have executed os.system during unpickling.
    Under the new code, the base64 string is just... a string. Returned
    as None. No deserialization, no execution.
    """
    from auth import load_user_session

    class Gadget:
        def __reduce__(self):
            # If this ever ran, it would create a marker file. We assert
            # the file is NOT created.
            return (os.system, ('echo PWNED > /tmp/c04_pwned_marker',))

    marker = pathlib.Path('/tmp/c04_pwned_marker')
    if marker.exists():
        marker.unlink()

    evil = base64.b64encode(pickle.dumps(Gadget())).decode('utf-8')

    with app.test_request_context('/'):
        from flask import session
        session['user_data'] = evil
        result = load_user_session()

    assert result is None
    assert not marker.exists(), \
        "The pickle gadget executed — pickle.loads was called!"


def test_empty_session_returns_none(app):
    from auth import load_user_session
    with app.test_request_context('/'):
        assert load_user_session() is None


# ─── Integration: login still stores session data correctly ──────────────────

def test_login_still_populates_session(client, regular_user):
    """save_user_session is called from the login route (app.py:101-105).
    Verify the round trip through a real HTTP login still works."""
    resp = client.post('/auth/login', json={
        'email': 'alice@example.com', 'password': 'alice-password'
    })
    assert resp.status_code == 200
    # Session cookie was set (Werkzeug 2.3+ API — cookie_jar is deprecated)
    assert client.get_cookie('session') is not None

    # And it's usable — a subsequent authenticated request succeeds
    follow = client.get('/tasks')
    assert follow.status_code == 200
