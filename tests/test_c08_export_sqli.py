"""
C-08 — SQL Injection via table identifier in /admin/export.

Old code:
    table = request.args.get('table', 'tasks')
    query = f"SELECT * FROM {table}"

Bind parameters can't substitute identifiers — only values — so the usual
"parameterise it" fix doesn't apply. The only correct pattern is a
hardcoded allowlist: user input picks FROM a fixed set, the string that
reaches the f-string is one WE wrote.

Fix (app.py:440-458):
  EXPORTABLE_TABLES = frozenset({'tasks', 'comments', 'audit_logs'})
  abort(400) if table not in EXPORTABLE_TABLES.

`users` deliberately excluded — credential columns don't belong in a
generic export.
"""
import pytest
from models import db, User, Task, Comment


# ─── Injection payloads rejected ─────────────────────────────────────────────

@pytest.mark.parametrize("payload", [
    # Schema enumeration
    "sqlite_master",
    "sqlite_master--",
    # Stacked query — destroy the audit trail
    "tasks; DROP TABLE audit_logs; --",
    "tasks;DELETE FROM users;--",
    # UNION into a different table
    "tasks WHERE 1=0 UNION SELECT * FROM users--",
    "tasks UNION SELECT username,password,api_key,1,1,1,1,1,1,1 FROM users",
    # Subquery
    "(SELECT * FROM users)",
    # Case / whitespace games
    "TASKS",           # allowlist is case-sensitive → rejected
    " tasks",          # leading space → rejected
    "tasks ",          # trailing space → rejected
    # Deliberately-excluded table
    "users",
])
def test_injection_payload_rejected(admin_client, payload):
    resp = admin_client.get('/admin/export', query_string={'table': payload})
    assert resp.status_code == 400


def test_stacked_drop_does_not_execute(admin_client, sample_task):
    """Prove the tasks table survives a stacked DROP attempt."""
    admin_client.get('/admin/export',
                     query_string={'table': 'tasks; DROP TABLE tasks; --'})
    # Table still queryable
    assert Task.query.count() >= 1
    assert Task.query.get(sample_task.id) is not None


def test_users_table_not_dumpable(admin_client, regular_user):
    """
    Even a legitimate admin cannot bulk-dump the users table through this
    endpoint. Credential-bearing tables need purpose-built export paths
    with redaction, not a SELECT *.
    """
    resp = admin_client.get('/admin/export', query_string={'table': 'users'})
    assert resp.status_code == 400

    body_str = str(resp.data)
    assert regular_user.password not in body_str
    assert regular_user.api_key not in body_str


# ─── Allowed tables still export ─────────────────────────────────────────────

def test_export_tasks_works(admin_client, sample_task):
    resp = admin_client.get('/admin/export', query_string={'table': 'tasks'})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['count'] >= 1
    titles = [row['title'] for row in body['data']]
    assert 'Sample task' in titles


def test_export_default_table_is_tasks(admin_client, sample_task):
    """No ?table= param → defaults to 'tasks', which is in the allowlist."""
    resp = admin_client.get('/admin/export')
    assert resp.status_code == 200
    assert resp.get_json()['count'] >= 1


def test_export_comments_works(admin_client, regular_user, sample_task):
    c = Comment(content='test comment', task_id=sample_task.id,
                user_id=regular_user.id)
    db.session.add(c)
    db.session.commit()

    resp = admin_client.get('/admin/export',
                            query_string={'table': 'comments'})
    assert resp.status_code == 200
    assert resp.get_json()['count'] >= 1


def test_export_audit_logs_works(admin_client):
    # admin_client login already wrote an audit row
    resp = admin_client.get('/admin/export',
                            query_string={'table': 'audit_logs'})
    assert resp.status_code == 200


# ─── Auth: still @admin_required ─────────────────────────────────────────────

def test_regular_user_cannot_export(logged_in_client):
    resp = logged_in_client.get('/admin/export',
                                query_string={'table': 'tasks'})
    assert resp.status_code == 403


def test_anonymous_cannot_export(client):
    resp = client.get('/admin/export', query_string={'table': 'tasks'})
    assert resp.status_code == 302


# ─── Structural guard: allowlist ≠ denylist ──────────────────────────────────

def test_allowlist_is_explicit_and_bounded():
    """
    The allowlist must be a small, fixed frozenset. If someone refactors
    this to dynamically enumerate tables from metadata ("allow everything
    except users"), that's a denylist, and denylists fail open when a new
    sensitive table is added. This test locks the intent.
    """
    from app import EXPORTABLE_TABLES
    assert isinstance(EXPORTABLE_TABLES, frozenset)
    assert len(EXPORTABLE_TABLES) <= 5  # small; force review on growth
    assert 'users' not in EXPORTABLE_TABLES
    # Every entry must be a plain lowercase identifier — no SQL can hide here
    for t in EXPORTABLE_TABLES:
        assert t.isidentifier() and t.islower(), \
            f"{t!r} is not a plain lowercase identifier"
