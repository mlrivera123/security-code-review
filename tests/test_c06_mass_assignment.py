"""
C-06 — Mass Assignment + IDOR regression tests.

The old update_profile handler had two flaws that multiplied:

  IDOR:            no `session['user_id'] == user_id` check — edit anyone.
  Mass assignment: `for k,v in request.form: setattr(user, k, v)` —
                   set any column that exists, including `role`.

Result: POST /profile/<self> -d 'role=admin' → instant admin.

Fix (app.py:186-204):
  - Ownership gate: 403 if session user ≠ path user.
  - Allowlist: PROFILE_EDITABLE_FIELDS = {'bio', 'preferences'}.
    Privileged keys are intersected away before setattr ever runs.

Same pattern applied to update_task (TASK_EDITABLE_FIELDS).
"""
import pytest
from models import db, User, Task
from conftest import login


# ─── IDOR: cannot edit someone else's profile ────────────────────────────────

def test_cannot_edit_other_users_profile(client, regular_user, other_user):
    """alice (regular_user) tries to edit bob (other_user) → 403."""
    login(client, 'alice@example.com', 'alice-password')

    resp = client.post(f'/profile/{other_user.id}', data={'bio': 'hacked'})

    assert resp.status_code == 403
    db.session.refresh(other_user)
    assert other_user.bio != 'hacked'


def test_cannot_edit_admin_profile_as_regular_user(client, regular_user,
                                                    admin_user):
    login(client, 'alice@example.com', 'alice-password')
    resp = client.post(f'/profile/{admin_user.id}', data={'bio': 'pwned'})
    assert resp.status_code == 403


# ─── Mass assignment: privileged fields are ignored ──────────────────────────

@pytest.mark.parametrize("field,value", [
    ('role', 'admin'),               # the headline exploit
    ('password', 'deadbeef' * 4),    # account takeover via hash overwrite
    ('api_key', 'attacker-key'),     # API-key replacement
    ('is_active', '0'),              # self-DoS / lock out others (pre-IDOR-fix)
    ('reset_token', 'known-token'),  # plant a reset token for later use
    ('id', '999'),                   # primary-key chaos
    ('email', 'admin@example.com'),  # identity confusion
    ('username', 'admin'),           # same
])
def test_privileged_field_ignored_on_own_profile(client, regular_user,
                                                  field, value):
    """
    Even on your OWN profile (ownership check passes), privileged fields
    must be silently dropped. We send the field, get 200 (not an error —
    the attacker learns nothing), and the column is unchanged.
    """
    login(client, 'alice@example.com', 'alice-password')
    before = getattr(regular_user, field)

    resp = client.post(f'/profile/{regular_user.id}', data={field: value})

    assert resp.status_code == 200  # silently ignored, not rejected
    db.session.refresh(regular_user)
    assert getattr(regular_user, field) == before, \
        f"{field!r} was changed from {before!r} to {getattr(regular_user, field)!r}"


def test_role_escalation_blocked_end_to_end(client, regular_user):
    """The full exploit chain: self-promote, then hit an admin route.
    Both steps must fail."""
    login(client, 'alice@example.com', 'alice-password')

    # Step 1: try to become admin
    client.post(f'/profile/{regular_user.id}', data={'role': 'admin'})
    db.session.refresh(regular_user)
    assert regular_user.role == 'user'

    # Step 2: even if step 1 had worked, the session was set at login time
    # from the DB value. But verify the admin route still refuses.
    admin_resp = client.get('/admin/users')
    assert admin_resp.status_code == 403


def test_mixed_payload_applies_only_allowed_fields(client, regular_user):
    """Send both allowed and forbidden fields in one request. The allowed
    ones stick; the forbidden ones don't."""
    login(client, 'alice@example.com', 'alice-password')

    resp = client.post(f'/profile/{regular_user.id}', data={
        'bio': 'legitimate new bio',      # allowed
        'preferences': '{"theme":"dark"}',  # allowed
        'role': 'admin',                    # forbidden
        'password': 'overwrite',            # forbidden
    })

    assert resp.status_code == 200
    db.session.refresh(regular_user)
    assert regular_user.bio == 'legitimate new bio'
    assert regular_user.preferences == '{"theme":"dark"}'
    assert regular_user.role == 'user'
    # Password unchanged — original hash still matches
    from auth import check_password
    assert check_password(regular_user.password, 'alice-password')


# ─── Happy path: allowed fields work ─────────────────────────────────────────

def test_can_edit_own_bio(client, regular_user):
    login(client, 'alice@example.com', 'alice-password')
    resp = client.post(f'/profile/{regular_user.id}',
                       data={'bio': 'hello world'})
    assert resp.status_code == 200
    db.session.refresh(regular_user)
    assert regular_user.bio == 'hello world'


def test_can_edit_own_preferences(client, regular_user):
    login(client, 'alice@example.com', 'alice-password')
    resp = client.post(f'/profile/{regular_user.id}',
                       data={'preferences': '{"lang":"en"}'})
    assert resp.status_code == 200
    db.session.refresh(regular_user)
    assert regular_user.preferences == '{"lang":"en"}'


# ─── Allowlist must never intersect with sensitive columns ───────────────────

def test_allowlist_contains_no_privileged_fields():
    """
    Structural guard: if a future PR adds 'role' or 'password' to
    PROFILE_EDITABLE_FIELDS, this test fails before any HTTP test runs.
    """
    from app import PROFILE_EDITABLE_FIELDS
    forbidden = {'id', 'role', 'password', 'api_key', 'is_active',
                 'reset_token', 'email', 'username', 'created_at'}
    overlap = PROFILE_EDITABLE_FIELDS & forbidden
    assert not overlap, f"allowlist contains privileged fields: {overlap}"


# ─── Task update: same pattern ───────────────────────────────────────────────

def test_task_update_ignores_created_by(logged_in_client, regular_user,
                                         other_user, sample_task):
    """Cannot forge task provenance by rewriting created_by."""
    original_creator = sample_task.created_by
    resp = logged_in_client.put(f'/tasks/{sample_task.id}', json={
        'title': 'updated title',       # allowed
        'created_by': other_user.id,    # forbidden
        'id': 999,                      # forbidden
    })
    assert resp.status_code == 200
    db.session.refresh(sample_task)
    assert sample_task.title == 'updated title'
    assert sample_task.created_by == original_creator
    assert sample_task.id != 999


def test_task_allowlist_contains_no_privileged_fields():
    from app import TASK_EDITABLE_FIELDS
    forbidden = {'id', 'created_by', 'created_at'}
    overlap = TASK_EDITABLE_FIELDS & forbidden
    assert not overlap, f"task allowlist contains privileged fields: {overlap}"


def test_task_legitimate_update_still_works(logged_in_client, sample_task):
    resp = logged_in_client.put(f'/tasks/{sample_task.id}', json={
        'title': 'new title',
        'status': 'in_progress',
        'priority': 'high',
        'description': 'new desc',
    })
    assert resp.status_code == 200
    db.session.refresh(sample_task)
    assert sample_task.title == 'new title'
    assert sample_task.status == 'in_progress'
    assert sample_task.priority == 'high'
