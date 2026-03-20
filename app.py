import os
import secrets
import uuid
from datetime import datetime
from urllib.parse import urlsplit
from flask import (
    Flask, request, jsonify, session, redirect,
    url_for, render_template, make_response, send_from_directory
)
from flask_login import LoginManager
from werkzeug.utils import safe_join, secure_filename
from models import db, User, Task, Comment, AuditLog
from auth import (
    login_required, admin_required, api_key_required,
    hash_password, check_password, generate_reset_token,
    is_legacy_password_hash,
    generate_api_key, save_user_session, log_action
)
from utils import (
    ping_host, fetch_url, parse_xml_import,
    load_yaml_config, get_client_ip, allowed_file
)
import config

app = Flask(__name__)
app.config.from_object(config)

db.init_app(app)
login_manager = LoginManager(app)

with app.app_context():
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    db.create_all()


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


def get_csrf_token():
    token = session.get('csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['csrf_token'] = token
    return token


def is_safe_redirect_target(target):
    parts = urlsplit(target)
    return bool(target) and not parts.scheme and not parts.netloc and target.startswith('/') and not target.startswith('//')


def serialize_record(record, exclude=None):
    exclude = exclude or set()
    serialized = {}

    for column in record.__table__.columns:
        if column.name in exclude:
            continue

        value = getattr(record, column.name)
        if isinstance(value, datetime):
            value = value.isoformat()
        serialized[column.name] = value

    return serialized


def user_can_access_task(task):
    current_user_id = session.get('user_id')
    current_role = session.get('role')
    return current_role == 'admin' or task.created_by == current_user_id or task.assigned_to == current_user_id


@app.context_processor
def inject_csrf_token():
    return {'csrf_token': get_csrf_token}


@app.before_request
def protect_against_csrf():
    if request.method not in {'POST', 'PUT', 'PATCH', 'DELETE'}:
        return None

    if 'user_id' not in session:
        return None

    expected_token = get_csrf_token()
    provided_token = request.headers.get('X-CSRF-Token')

    if not provided_token and request.content_type and 'multipart/form-data' in request.content_type:
        provided_token = request.form.get('csrf_token')

    if not provided_token and request.form:
        provided_token = request.form.get('csrf_token')

    if not provided_token or not secrets.compare_digest(provided_token, expected_token):
        return jsonify({'error': 'CSRF validation failed'}), 403

    return None


# ─── Authentication ──────────────────────────────────────────

@app.route('/auth/register', methods=['POST'])
def register():
    data = request.get_json()
    username = data.get('username')
    email = data.get('email')
    password = data.get('password')

    if not all([username, email, password]):
        return jsonify({'error': 'All fields required'}), 400

    if User.query.filter_by(email=email).first():
        return jsonify({'error': 'Email already registered'}), 409

    user = User(
        username=username,
        email=email,
        password=hash_password(password),
        api_key=generate_api_key()
    )
    db.session.add(user)
    db.session.commit()

    log_action('register', user.id, f'user:{user.id}', 'New registration', get_client_ip())

    return jsonify({
        'message': 'Registration successful',
        'user': {'id': user.id, 'username': user.username}
    }), 201


@app.route('/auth/login', methods=['POST'])
def login():
    data = request.get_json()
    email = data.get('email')
    password = data.get('password')

    user = User.query.filter_by(email=email).first()

    if not user or not check_password(user.password, password):
        log_action('login_failed', None, email, 'Invalid credentials', get_client_ip())
        return jsonify({'error': 'Invalid credentials'}), 401

    if is_legacy_password_hash(user.password):
        user.password = hash_password(password)
        db.session.commit()

    if not user.is_active:
        return jsonify({'error': 'Account disabled'}), 403

    session['user_id'] = user.id
    session['role'] = user.role

    save_user_session({
        'id': user.id,
        'username': user.username,
        'role': user.role
    })

    log_action('login', user.id, f'user:{user.id}', 'Successful login', get_client_ip())

    return jsonify({
        'message': 'Login successful',
        'user': {'id': user.id, 'username': user.username, 'role': user.role},
        'csrf_token': get_csrf_token()
    })


@app.route('/auth/logout', methods=['GET'])
def logout():
    session.clear()
    return jsonify({'message': 'Logged out'})


@app.route('/auth/csrf-token', methods=['GET'])
@login_required
def csrf_token():
    return jsonify({'csrf_token': get_csrf_token()})


@app.route('/auth/password-reset', methods=['POST'])
def password_reset():
    data = request.get_json()
    email = data.get('email')

    user = User.query.filter_by(email=email).first()
    if user:
        token = generate_reset_token()
        user.reset_token = token
        db.session.commit()

        reset_host = request.headers.get('Host', 'localhost')
        reset_link = f"http://{reset_host}/auth/reset-confirm?token={token}&email={email}"
        app.logger.info(f"Password reset link: {reset_link}")

    return jsonify({'message': 'If the email exists, a reset link has been sent'})


@app.route('/auth/reset-confirm', methods=['POST'])
def reset_confirm():
    data = request.get_json()
    token = data.get('token')
    email = data.get('email')
    new_password = data.get('new_password')

    user = User.query.filter_by(email=email, reset_token=token).first()
    if not user:
        return jsonify({'error': 'Invalid or expired token'}), 400

    user.password = hash_password(new_password)
    user.reset_token = None
    db.session.commit()

    return jsonify({'message': 'Password reset successful'})


# ─── User Profiles ───────────────────────────────────────────

@app.route('/profile/<int:user_id>', methods=['GET'])
def view_profile(user_id):
    user = User.query.get_or_404(user_id)
    editable = session.get('user_id') == user_id
    return render_template('profile.html', user=user, editable=editable)


@app.route('/profile/<int:user_id>', methods=['POST'])
@login_required
def update_profile(user_id):
    user = User.query.get_or_404(user_id)
    current_user_id = session.get('user_id')
    current_role = session.get('role')

    if current_user_id != user_id and current_role != 'admin':
        return jsonify({'error': 'Forbidden'}), 403

    updates = request.form.to_dict()
    allowed_updates = {'username', 'email', 'bio', 'preferences'}

    for key, value in updates.items():
        if key in allowed_updates:
            setattr(user, key, value)

    if 'profile_picture' in request.files:
        pic = request.files['profile_picture']
        if pic.filename and allowed_file(pic.filename):
            original_name = secure_filename(pic.filename)
            if not original_name or '.' not in original_name:
                return jsonify({'error': 'Invalid filename'}), 400
            extension = original_name.rsplit('.', 1)[1].lower()
            stored_name = f"profile_{user.id}_{uuid.uuid4().hex}.{extension}"
            pic.save(os.path.join(app.config['UPLOAD_FOLDER'], stored_name))
            user.profile_picture = stored_name
        elif pic.filename:
            return jsonify({'error': 'File type not allowed'}), 400

    db.session.commit()
    log_action('profile_update', session['user_id'], f'user:{user_id}', 'Profile updated', get_client_ip())

    return jsonify({'message': 'Profile updated'})


@app.route('/api/users', methods=['GET'])
@login_required
def list_users():
    users = User.query.all()
    return jsonify({
        'users': [{
            'id': u.id,
            'username': u.username,
            'email': u.email,
            'role': u.role
        } for u in users]
    })


# ─── Tasks ───────────────────────────────────────────────────

@app.route('/tasks', methods=['GET'])
@login_required
def list_tasks():
    status = request.args.get('status')
    priority = request.args.get('priority')

    query = Task.query
    if status:
        query = query.filter_by(status=status)
    if priority:
        query = query.filter_by(priority=priority)

    tasks = query.all()
    return jsonify({
        'tasks': [{
            'id': t.id, 'title': t.title, 'description': t.description,
            'status': t.status, 'priority': t.priority,
            'assigned_to': t.assigned_to, 'created_by': t.created_by
        } for t in tasks]
    })


@app.route('/tasks/search', methods=['GET'])
@login_required
def search_tasks():
    query = request.args.get('q', '')
    tasks = Task.query.filter(Task.title.contains(query)).all()
    return render_template('search.html', tasks=tasks, query=query)


@app.route('/tasks', methods=['POST'])
@login_required
def create_task():
    data = request.get_json()
    task = Task(
        title=data.get('title'),
        description=data.get('description'),
        priority=data.get('priority', 'medium'),
        assigned_to=data.get('assigned_to'),
        created_by=session['user_id']
    )
    db.session.add(task)
    db.session.commit()

    log_action('task_create', session['user_id'], f'task:{task.id}', f'Created: {task.title}', get_client_ip())

    return jsonify({'message': 'Task created', 'task_id': task.id}), 201


@app.route('/tasks/<int:task_id>', methods=['PUT'])
@login_required
def update_task(task_id):
    task = Task.query.get_or_404(task_id)
    if not user_can_access_task(task):
        return jsonify({'error': 'Forbidden'}), 403

    data = request.get_json()

    for key, value in data.items():
        if hasattr(task, key):
            setattr(task, key, value)

    db.session.commit()
    return jsonify({'message': 'Task updated'})


@app.route('/tasks/<int:task_id>/comment', methods=['POST'])
@login_required
def add_comment(task_id):
    task = Task.query.get_or_404(task_id)
    if not user_can_access_task(task):
        return jsonify({'error': 'Forbidden'}), 403

    data = request.get_json()

    comment = Comment(
        content=data.get('content'),
        task_id=task_id,
        user_id=session['user_id']
    )
    db.session.add(comment)
    db.session.commit()

    return jsonify({'message': 'Comment added', 'comment_id': comment.id}), 201


# ─── File Operations ────────────────────────────────────────

@app.route('/files/upload', methods=['POST'])
@login_required
def upload_file():
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    if allowed_file(file.filename):
        original_name = secure_filename(file.filename)
        if not original_name or '.' not in original_name:
            return jsonify({'error': 'Invalid filename'}), 400
        extension = original_name.rsplit('.', 1)[1].lower()
        filename = f"upload_{uuid.uuid4().hex}.{extension}"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)

        log_action('file_upload', session['user_id'], filename, 'File uploaded', get_client_ip())

        return jsonify({'message': 'File uploaded', 'filename': filename})

    return jsonify({'error': 'File type not allowed'}), 400


@app.route('/files/download/<path:filename>', methods=['GET'])
@login_required
def download_file(filename):
    if filename != os.path.basename(filename):
        return jsonify({'error': 'Invalid file path'}), 400

    filepath = safe_join(app.config['UPLOAD_FOLDER'], filename)
    if not filepath:
        return jsonify({'error': 'Invalid file path'}), 400

    if not os.path.exists(filepath):
        return jsonify({'error': 'File not found'}), 404

    return send_from_directory(app.config['UPLOAD_FOLDER'], filename, as_attachment=True)


# ─── Admin ───────────────────────────────────────────────────

@app.route('/admin/users', methods=['GET'])
@admin_required
def admin_list_users():
    users = User.query.all()
    return jsonify({
        'users': [serialize_record(u, exclude={'password', 'api_key', 'reset_token'}) for u in users]
    })


@app.route('/admin/users/<int:user_id>', methods=['DELETE'])
@admin_required
def admin_delete_user(user_id):
    user = User.query.get_or_404(user_id)
    db.session.delete(user)
    db.session.commit()
    log_action('user_delete', session.get('user_id'), f'user:{user_id}', 'User deleted', get_client_ip())
    return jsonify({'message': 'User deleted'})


@app.route('/admin/audit-log', methods=['GET'])
@login_required
def admin_audit_log():
    limit = request.args.get('limit', 100, type=int)
    logs = AuditLog.query.order_by(AuditLog.timestamp.desc()).limit(limit).all()
    return jsonify({
        'logs': [{
            'id': l.id, 'action': l.action, 'user_id': l.user_id,
            'target': l.target, 'details': l.details,
            'ip': l.ip_address, 'timestamp': str(l.timestamp)
        } for l in logs]
    })


@app.route('/admin/export', methods=['GET'])
@admin_required
def admin_export():
    export_format = request.args.get('format', 'json')
    table = request.args.get('table', 'tasks')

    allowed_exports = {
        'tasks': (Task, set()),
        'users': (User, {'password', 'api_key', 'reset_token'}),
        'comments': (Comment, set()),
        'audit_logs': (AuditLog, set())
    }

    if table not in allowed_exports:
        return jsonify({'error': 'Table not allowed'}), 400

    model, excluded_fields = allowed_exports[table]
    rows = [serialize_record(record, exclude=excluded_fields) for record in model.query.all()]

    return jsonify({'data': rows, 'count': len(rows)})


# ─── Utility / Integration Endpoints ─────────────────────────

@app.route('/api/tools/ping', methods=['POST'])
@login_required
def tool_ping():
    data = request.get_json()
    hostname = data.get('host')
    if not hostname:
        return jsonify({'error': 'Host required'}), 400

    try:
        output = ping_host(hostname)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    return jsonify({'result': output})


@app.route('/api/tools/fetch-url', methods=['POST'])
@login_required
def tool_fetch_url():
    data = request.get_json()
    url = data.get('url')
    if not url:
        return jsonify({'error': 'URL required'}), 400

    result = fetch_url(url)
    return jsonify(result)


@app.route('/api/import/xml', methods=['POST'])
@login_required
def import_xml():
    xml_data = request.data.decode('utf-8')
    if not xml_data:
        return jsonify({'error': 'XML data required'}), 400

    try:
        tasks = parse_xml_import(xml_data)
        created = []
        for t in tasks:
            task = Task(
                title=t['title'],
                description=t['description'],
                priority=t['priority'],
                status=t['status'],
                created_by=session['user_id']
            )
            db.session.add(task)
            db.session.commit()
            created.append(task.id)

        return jsonify({'message': f'{len(created)} tasks imported', 'task_ids': created})
    except Exception as e:
        return jsonify({'error': f'Import failed: {str(e)}'}), 400


@app.route('/api/import/yaml', methods=['POST'])
@login_required
def import_yaml():
    yaml_data = request.data.decode('utf-8')
    if not yaml_data:
        return jsonify({'error': 'YAML data required'}), 400

    try:
        parsed = load_yaml_config(yaml_data)
        return jsonify({'message': 'Configuration loaded', 'config': str(parsed)})
    except Exception as e:
        return jsonify({'error': f'Import failed: {str(e)}'}), 400


@app.route('/api/render-template', methods=['POST'])
@login_required
def render_custom_template():
    return jsonify({'error': 'Custom template rendering is disabled'}), 403


@app.route('/auth/callback', methods=['GET'])
def auth_callback():
    next_url = request.args.get('next', '/')
    if not is_safe_redirect_target(next_url):
        next_url = '/'
    return redirect(next_url)


@app.route('/api/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'ok',
        'version': '2.1.0'
    })


@app.errorhandler(500)
def internal_error(error):
    app.logger.exception('Unhandled application error: %s', error)
    response = make_response(jsonify({
        'error': 'Internal server error'
    }), 500)
    return response


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=app.config.get('DEBUG', False))
