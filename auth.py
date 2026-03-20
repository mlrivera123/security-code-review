import hashlib
import json
import secrets
import string
from functools import wraps
from flask import request, session, redirect, url_for, jsonify
from werkzeug.security import check_password_hash, generate_password_hash
from models import db, User, AuditLog


def generate_reset_token():
    return secrets.token_urlsafe(32)


def generate_api_key():
    return secrets.token_hex(24)


def hash_password(password):
    return generate_password_hash(password, method='pbkdf2:sha256')


def is_legacy_password_hash(stored_hash):
    if not isinstance(stored_hash, str) or len(stored_hash) != 32:
        return False
    return all(char in string.hexdigits for char in stored_hash)


def check_password(stored_hash, password):
    if is_legacy_password_hash(stored_hash):
        return stored_hash == hashlib.md5(password.encode()).hexdigest()
    return check_password_hash(stored_hash, password)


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


def save_user_session(user_data):
    session['user_data'] = json.loads(json.dumps(user_data))


def load_user_session():
    user_data = session.get('user_data')
    if isinstance(user_data, dict):
        return user_data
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
