"""
C-01 — SQL Injection / Authentication Bypass regression tests.

The old login handler built its query with f-string interpolation:
    f"SELECT * FROM users WHERE email = '{email}' AND password = '{...}'"
Any single-quote in the email broke out of the literal and rewrote the
WHERE clause. These tests prove that:

  1. The classic tautology payload no longer logs in.
  2. The payload doesn't crash the route either (no 500 from a broken query).
  3. Legitimate credentials still work — no regression.
  4. The 401 response is identical for "no such user" and "wrong password"
     so we didn't accidentally create a user-enumeration oracle.
"""
import pytest
from conftest import login


# ─── Exploit attempts must fail ──────────────────────────────────────────────

@pytest.mark.parametrize("payload", [
    "' OR 1=1 --",
    "' OR '1'='1' --",
    "' OR role='admin' --",
    "admin@example.com' --",         # comment out the password clause
    "'; DROP TABLE users; --",       # stacked query
    "' UNION SELECT * FROM users --",
])
def test_sqli_payload_rejected(client, admin_user, payload):
    """Every injection payload must return 401 with no session cookie."""
    resp = login(client, email=payload, password="anything")

    assert resp.status_code == 401
    assert resp.get_json() == {'error': 'Invalid credentials'}

    # No session established — a follow-up authenticated request is refused.
    # /tasks is @login_required and redirects (302) to /auth/login when
    # no session is present.
    follow = client.get('/tasks')
    assert follow.status_code in (302, 401)


def test_sqli_does_not_break_query(client, admin_user):
    """
    A single quote in the email used to produce a syntactically broken SQL
    statement → 500. Parameterised queries treat it as a literal, so the
    lookup simply finds no row → clean 401.
    """
    resp = login(client, email="o'malley@example.com", password="x")
    assert resp.status_code == 401  # not 500


def test_users_table_survives_stacked_query(client, admin_user):
    """
    The stacked-query payload would have dropped the users table under the
    old code. Prove the table is intact by logging in normally afterwards.
    """
    login(client, email="'; DROP TABLE users; --", password="x")

    resp = login(client, email="admin@example.com", password="admin-password")
    assert resp.status_code == 200  # table still exists, row still there


# ─── Legitimate flows must still work ────────────────────────────────────────

def test_valid_credentials_still_work(client, regular_user):
    resp = login(client, email="alice@example.com", password="alice-password")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body['message'] == 'Login successful'
    assert body['user']['username'] == 'alice'
    assert body['user']['role'] == 'user'

    # Session is live — an authenticated route succeeds.
    follow = client.get('/tasks')
    assert follow.status_code == 200


def test_wrong_password_rejected(client, regular_user):
    resp = login(client, email="alice@example.com", password="wrong")
    assert resp.status_code == 401


def test_unknown_email_rejected(client, regular_user):
    resp = login(client, email="nobody@example.com", password="whatever")
    assert resp.status_code == 401


def test_no_user_enumeration_oracle(client, regular_user):
    """
    Moving the password check into Python could accidentally introduce a
    timing or response-body oracle distinguishing "user exists, wrong pw"
    from "user doesn't exist". We assert the bodies are byte-identical.
    (Timing is out of scope for a unit test — would need a statistical
    harness — but the response shape is the low-hanging fruit.)
    """
    wrong_pw = login(client, "alice@example.com", "wrong")
    no_user = login(client, "ghost@example.com", "whatever")

    assert wrong_pw.status_code == no_user.status_code == 401
    assert wrong_pw.get_json() == no_user.get_json()


def test_disabled_account_still_returns_403(app, client, regular_user):
    """The is_active gate at app.py:96 is downstream of our change — verify
    it still fires."""
    regular_user.is_active = False
    from models import db
    db.session.commit()

    resp = login(client, "alice@example.com", "alice-password")
    assert resp.status_code == 403
    assert resp.get_json() == {'error': 'Account disabled'}
