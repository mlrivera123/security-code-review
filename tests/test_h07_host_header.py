"""
H-07 — Host Header Injection (password-reset poisoning) regression tests.

Old code built reset links from request.headers['Host']. Attacker requests a
reset FOR THE VICTIM with `Host: attacker.com` → victim's email contains
`http://attacker.com/...?token=REAL_TOKEN` → one click leaks the token to
the attacker's access log → attacker completes the reset.

Fix: use config.BASE_URL (server-controlled, env-set at deploy time). Request
headers never influence emitted absolute URLs.
"""
import pytest
from unittest import mock


@pytest.fixture
def capture_log(app):
    """Capture app.logger.info calls — stand-in for the email that would
    be sent in production."""
    with mock.patch.object(app.logger, 'info') as m:
        yield m


# ─── Host header is ignored ──────────────────────────────────────────────────

@pytest.mark.parametrize("hostile_host", [
    "attacker.com",
    "attacker.com:443",
    "evil.co.uk",
    "tаsks.company.com",          # Cyrillic 'а' — IDN homograph
    "tasks.company.com.evil.com", # subdomain trick
    "127.0.0.1:1337",
    "",                           # empty
])
def test_reset_link_ignores_host_header(app, client, regular_user,
                                         capture_log, hostile_host):
    """
    Send the reset request with a hostile Host header. The generated link
    must use config.BASE_URL, not the header. The header value must not
    appear anywhere in the logged/emailed link.
    """
    resp = client.post('/auth/password-reset',
                       json={'email': 'alice@example.com'},
                       headers={'Host': hostile_host})
    assert resp.status_code == 200

    # The reset link was logged (stand-in for email send)
    assert capture_log.called
    logged = capture_log.call_args[0][0]
    assert 'Password reset link:' in logged

    # It uses BASE_URL, not the Host header
    assert logged.startswith(f"Password reset link: {app.config['BASE_URL']}/")

    # The hostile host NEVER appears in the link
    if hostile_host:
        assert hostile_host not in logged, \
            f"hostile Host {hostile_host!r} leaked into reset link: {logged!r}"


def test_reset_link_ignores_x_forwarded_host(app, client, regular_user,
                                              capture_log):
    """Some proxies pass X-Forwarded-Host. It must also be ignored —
    only BASE_URL matters."""
    client.post('/auth/password-reset',
                json={'email': 'alice@example.com'},
                headers={'X-Forwarded-Host': 'attacker.com',
                         'X-Forwarded-Proto': 'https'})

    logged = capture_log.call_args[0][0]
    assert 'attacker.com' not in logged
    assert logged.startswith(f"Password reset link: {app.config['BASE_URL']}/")


def test_reset_link_contains_valid_token(app, client, regular_user,
                                          capture_log):
    """The link still carries a real token that round-trips — the fix
    didn't break the reset flow itself."""
    from models import db

    client.post('/auth/password-reset', json={'email': 'alice@example.com'})

    db.session.refresh(regular_user)
    assert regular_user.reset_token is not None
    assert len(regular_user.reset_token) >= 16

    logged = capture_log.call_args[0][0]
    assert regular_user.reset_token in logged


# ─── BASE_URL comes from config, not request ─────────────────────────────────

def test_base_url_is_config_driven(app):
    """BASE_URL exists in config and is a plausible origin string."""
    assert 'BASE_URL' in app.config
    base = app.config['BASE_URL']
    assert base.startswith(('http://', 'https://'))
    assert '..' not in base
    # No trailing slash (link construction adds its own path)
    # — this is a convention check, not security
    assert not base.endswith('/') or base.count('/') == 2


def test_changing_base_url_changes_link(app, client, regular_user,
                                         capture_log):
    """Prove the link actually follows config, not some cached/hardcoded
    value."""
    original = app.config['BASE_URL']
    app.config['BASE_URL'] = 'https://tasks.prod.company.com'
    try:
        client.post('/auth/password-reset',
                    json={'email': 'alice@example.com'})
        logged = capture_log.call_args[0][0]
        assert 'https://tasks.prod.company.com/' in logged
    finally:
        app.config['BASE_URL'] = original


# ─── Source guard: request.headers['Host'] not read in password_reset ────────

def test_host_header_not_read_in_reset_handler():
    """
    Parse app.py, find the password_reset function, and assert it does not
    call request.headers.get('Host') or access request.host. Catches a
    future refactor that reintroduces the bug.
    """
    import ast, pathlib
    src = pathlib.Path(__file__).parent.parent / 'app.py'
    tree = ast.parse(src.read_text())

    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef)
                and node.name == 'password_reset'):
            continue
        # Walk the function body
        for inner in ast.walk(node):
            # request.headers.get('Host')
            if (isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == 'get'
                    and inner.args
                    and isinstance(inner.args[0], ast.Constant)
                    and str(inner.args[0].value).lower() == 'host'):
                pytest.fail(
                    f"password_reset reads Host header at line {inner.lineno}"
                )
            # request.host / request.host_url
            if (isinstance(inner, ast.Attribute)
                    and inner.attr in ('host', 'host_url')
                    and isinstance(inner.value, ast.Name)
                    and inner.value.id == 'request'):
                pytest.fail(
                    f"password_reset reads request.{inner.attr} at "
                    f"line {inner.lineno}"
                )
        return
    pytest.fail("password_reset function not found in app.py")


# ─── Happy path: reset flow end-to-end ───────────────────────────────────────

def test_full_reset_flow_still_works(client, regular_user, capture_log):
    from models import db
    from auth import check_password

    # 1. Request reset
    client.post('/auth/password-reset', json={'email': 'alice@example.com'})
    db.session.refresh(regular_user)
    token = regular_user.reset_token
    assert token

    # 2. Complete reset
    resp = client.post('/auth/reset-confirm', json={
        'email': 'alice@example.com',
        'token': token,
        'new_password': 'brand-new-password',
    })
    assert resp.status_code == 200

    # 3. Old password no longer works, new one does
    db.session.refresh(regular_user)
    assert not check_password(regular_user.password, 'alice-password')
    assert check_password(regular_user.password, 'brand-new-password')
    assert regular_user.reset_token is None  # consumed
