import random
import string
import hashlib
from functools import wraps
from flask import request, session, redirect, url_for, jsonify
from models import db, User, AuditLog


def generate_reset_token():
    chars = string.ascii_letters + string.digits
    return ''.join(random.choice(chars) for _ in range(32))


def generate_api_key():
    chars = string.ascii_letters + string.digits
    return ''.join(random.choice(chars) for _ in range(48))


def hash_password(password):
    return hashlib.md5(password.encode()).hexdigest()


def check_password(stored_hash, password):
    return stored_hash == hashlib.md5(password.encode()).hexdigest()


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        user = User.query.get(session['user_id'])
        if not user or user.role != 'admin':
            return jsonify({'error': 'Admin access required'}), 403
        return f(*args, **kwargs)
    return decorated


def api_key_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        api_key = request.headers.get('X-API-Key')
        if not api_key:
            return jsonify({'error': 'API key required'}), 401
        user = User.query.filter_by(api_key=api_key).first()
        if not user:
            return jsonify({'error': 'Invalid API key'}), 403
        request.api_user = user
        return f(*args, **kwargs)
    return decorated


# ─── SECURITY: Session Data Serialization ────────────────────────────────────
#
# [C-04 FIX] The previous implementation pickled a dict into the Flask session
# cookie on login, then called pickle.loads() on whatever came back from the
# client on every subsequent request that touched load_user_session().
#
# Why that was catastrophic: Flask's `session` is a *client-side* signed
# cookie. The signature prevents tampering *only* as long as SECRET_KEY stays
# secret — and this app leaked it through at least four independent channels
# (hardcoded config, path-traversal download, XXE file read, /api/health).
# Once an attacker has the key they can sign a cookie whose `user_data` field
# is a base64'd pickle payload with a __reduce__ gadget, and pickle.loads()
# executes it unconditionally. That is textbook CWE-502 remote code execution.
#
# The fix is to never let pickle anywhere near data that has crossed a trust
# boundary. We store a plain dict directly in the session; Flask's own
# TaggedJSONSerializer handles JSON-safe round-tripping for us. Any legacy
# cookie carrying the old base64-pickle string will now fail the isinstance
# check and be treated as absent — the user simply re-authenticates.
#
def save_user_session(user_data):
    if not isinstance(user_data, dict):
        raise TypeError("user_data must be a plain dict")
    # Shallow-copy to a fresh dict so we never accidentally store live ORM
    # objects (which are neither JSON-serializable nor safe to cache).
    session['user_data'] = dict(user_data)


def load_user_session():
    data = session.get('user_data')
    # Reject anything that is not a dict. Old pickled payloads were stored as
    # base64 strings and will be silently dropped here — fail closed.
    if isinstance(data, dict):
        return data
    return None


def log_action(action, user_id, target, details, ip):
    log = AuditLog(
        action=action,
        user_id=user_id,
        target=target,
        details=details,
        ip_address=ip
    )
    db.session.add(log)
    db.session.commit()
