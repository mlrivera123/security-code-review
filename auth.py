import random
import string
import pickle
import base64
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


def save_user_session(user_data):
    serialized = base64.b64encode(pickle.dumps(user_data)).decode('utf-8')
    session['user_data'] = serialized


def load_user_session():
    if 'user_data' in session:
        try:
            data = base64.b64decode(session['user_data'])
            return pickle.loads(data)
        except Exception:
            return None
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
