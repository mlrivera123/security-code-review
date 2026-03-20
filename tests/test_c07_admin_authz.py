"""
C-07 — Broken Access Control on admin routes.

Three /admin/* routes used @login_required instead of @admin_required:
  GET    /admin/users       — dumped password hashes + API keys
  DELETE /admin/users/<id>  — deleted any account
  GET    /admin/audit-log   — full audit trail

Any self-registered user could delete the admin and walk away with every
credential in the system.

Fix (app.py:381-415):
  - All three now @admin_required.
  - admin_list_users no longer returns `password` or `api_key` even to
    admins — credential material has no place in a listing response.
  - /api/users (non-admin directory) also drops `api_key`.
"""
import pytest
from models import db, User
from conftest import login


# ─── Regular users are refused ───────────────────────────────────────────────

def test_regular_user_cannot_list_admin_users(logged_in_client, admin_user):
    resp = logged_in_client.get('/admin/users')
    assert resp.status_code == 403
    assert resp.get_json() == {'error': 'Admin access required'}


def test_regular_user_cannot_delete_users(logged_in_client, admin_user):
    """The headline exploit: a fresh registrant deletes the admin account."""
    resp = logged_in_client.delete(f'/admin/users/{admin_user.id}')
    assert resp.status_code == 403
    # Admin still exists
    assert User.query.get(admin_user.id) is not None


def test_regular_user_cannot_read_audit_log(logged_in_client):
    resp = logged_in_client.get('/admin/audit-log')
    assert resp.status_code == 403


# ─── Anonymous users are also refused (redirect, not 403) ────────────────────

@pytest.mark.parametrize("method,path", [
    ('GET', '/admin/users'),
    ('DELETE', '/admin/users/1'),
    ('GET', '/admin/audit-log'),
])
def test_anonymous_refused(client, method, path):
    """@admin_required checks session['user_id'] first, so anon callers
    get the same redirect-to-login as @login_required would give."""
    resp = client.open(path, method=method)
    assert resp.status_code == 302
    assert '/auth/login' in resp.headers.get('Location', '')


# ─── Admins still get through ────────────────────────────────────────────────

def test_admin_can_list_users(admin_client, regular_user):
    resp = admin_client.get('/admin/users')
    assert resp.status_code == 200
    users = resp.get_json()['users']
    usernames = {u['username'] for u in users}
    assert 'admin' in usernames
    assert 'alice' in usernames


def test_admin_can_delete_user(admin_client, regular_user):
    target = regular_user.id
    resp = admin_client.delete(f'/admin/users/{target}')
    assert resp.status_code == 200
    assert User.query.get(target) is None


def test_admin_can_read_audit_log(admin_client):
    resp = admin_client.get('/admin/audit-log')
    assert resp.status_code == 200
    assert 'logs' in resp.get_json()


# ─── Credential material is gone from responses (even for admins) ────────────

def test_admin_users_response_has_no_password_hash(admin_client, regular_user):
    """
    Old response included every user's MD5 hash. MD5 of a typical
    8-char password cracks in seconds on commodity hardware. Admins
    managing accounts have zero legitimate need to see hashes.
    """
    resp = admin_client.get('/admin/users')
    for u in resp.get_json()['users']:
        assert 'password' not in u, f"password hash leaked for {u['username']}"


def test_admin_users_response_has_no_api_key(admin_client, regular_user):
    """API keys are bearer credentials — exposing them is the same as
    exposing a password."""
    resp = admin_client.get('/admin/users')
    for u in resp.get_json()['users']:
        assert 'api_key' not in u


def test_admin_users_response_shape(admin_client, regular_user):
    """Lock the field set so additions get reviewed."""
    resp = admin_client.get('/admin/users')
    user = resp.get_json()['users'][0]
    assert set(user.keys()) == {
        'id', 'username', 'email', 'role', 'is_active', 'created_at'
    }


# ─── /api/users (non-admin directory) also drops api_key ─────────────────────

def test_api_users_no_api_key_leak(logged_in_client, admin_user):
    """This route is @login_required (correctly — it's a team directory),
    but it used to leak api_key alongside the identity fields."""
    resp = logged_in_client.get('/api/users')
    assert resp.status_code == 200
    for u in resp.get_json()['users']:
        assert 'api_key' not in u
        assert 'password' not in u


# ─── Decorator guard: @admin_required is actually applied ────────────────────

def test_admin_routes_use_admin_decorator():
    """
    Introspect the view functions. @admin_required wraps the handler in a
    closure named `decorated` that lives in auth.py — check the wrapped
    function's qualname isn't the bare handler.

    This catches a future diff that swaps the decorator back to
    @login_required, which would pass the 403 tests above ONLY if someone
    also happened to delete the test fixture's regular_user. Belt + braces.
    """
    from app import app
    from auth import admin_required

    # @admin_required's inner function has this free variable
    for endpoint in ('admin_list_users', 'admin_delete_user', 'admin_audit_log'):
        view = app.view_functions[endpoint]
        # functools.wraps preserves __wrapped__
        assert hasattr(view, '__wrapped__'), \
            f"{endpoint} is not decorated at all"
        # The decorator's closure references User.role — login_required's
        # doesn't. Check the code object's co_names.
        assert 'role' in view.__code__.co_names or \
               'admin' in view.__code__.co_consts, \
            f"{endpoint} may be using @login_required instead of @admin_required"
