"""
Shared pytest fixtures for the security regression suite.

We stand up a real Flask test client against an in-memory SQLite database so
every test exercises the actual route handlers, decorators, and ORM layer —
no mocking of the code under test.
"""
import os

# Config is import-time, so the secret must exist before `import app`.
os.environ.setdefault('TASKMANAGER_SECRET_KEY', 'test-key-do-not-use-in-prod')
os.environ.setdefault('TASKMANAGER_DATABASE_URI', 'sqlite:///:memory:')

import pytest
from app import app as flask_app
from models import db, User, Task
from auth import hash_password, generate_api_key


# ─── Test-only routes ────────────────────────────────────────────────────────
# Flask 2.3 forbids registering routes after the first request is served, and
# all tests share the module-level `flask_app`. So any route a test needs must
# be registered here, at import time, before any fixture hands out a client.
# These endpoints are invisible to production — they only exist when the test
# suite imports conftest.

@flask_app.route('/_test/boom-runtime')
def _test_boom_runtime():
    raise RuntimeError("intentional test failure — sensitive: hunter2")


@flask_app.route('/_test/boom-value')
def _test_boom_value():
    raise ValueError("different exception type")


@flask_app.route('/_test/boom-key')
def _test_boom_key():
    raise KeyError("yet another type")


@pytest.fixture
def app():
    flask_app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
    )
    with flask_app.app_context():
        db.drop_all()
        db.create_all()
        yield flask_app
        db.session.rollback()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def regular_user(app):
    """A non-admin user with known credentials."""
    u = User(
        username='alice',
        email='alice@example.com',
        password=hash_password('alice-password'),
        role='user',
        api_key=generate_api_key(),
    )
    db.session.add(u)
    db.session.commit()
    return u


@pytest.fixture
def admin_user(app):
    u = User(
        username='admin',
        email='admin@example.com',
        password=hash_password('admin-password'),
        role='admin',
        api_key=generate_api_key(),
    )
    db.session.add(u)
    db.session.commit()
    return u


@pytest.fixture
def other_user(app):
    """A second non-admin user — the victim in IDOR tests."""
    u = User(
        username='bob',
        email='bob@example.com',
        password=hash_password('bob-password'),
        role='user',
        api_key=generate_api_key(),
    )
    db.session.add(u)
    db.session.commit()
    return u


@pytest.fixture
def sample_task(app, regular_user):
    t = Task(
        title='Sample task',
        description='desc',
        priority='medium',
        status='open',
        created_by=regular_user.id,
    )
    db.session.add(t)
    db.session.commit()
    return t


def login(client, email, password):
    """Helper: perform a real login via the HTTP route."""
    return client.post('/auth/login', json={'email': email, 'password': password})


@pytest.fixture
def logged_in_client(client, regular_user):
    """A test client with an active non-admin session."""
    resp = login(client, 'alice@example.com', 'alice-password')
    assert resp.status_code == 200, f"login fixture failed: {resp.get_json()}"
    return client


@pytest.fixture
def admin_client(client, admin_user):
    """A test client with an active admin session."""
    resp = login(client, 'admin@example.com', 'admin-password')
    assert resp.status_code == 200, f"admin login fixture failed: {resp.get_json()}"
    return client
