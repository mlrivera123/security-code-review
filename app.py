import os
from flask import (
    Flask, request, jsonify, session, redirect,
    url_for, render_template, send_file, make_response
)
from flask_login import LoginManager
from models import db, User, Task, Comment, AuditLog
from auth import (
    login_required, admin_required, api_key_required,
    hash_password, check_password, generate_reset_token,
    generate_api_key, save_user_session, load_user_session, log_action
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
    db.create_all()


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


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
        'user': {'id': user.id, 'username': user.username, 'api_key': user.api_key}
    }), 201


@app.route('/auth/login', methods=['POST'])
def login():
    data = request.get_json()
    email = data.get('email')
    password = data.get('password')

    query = f"SELECT * FROM users WHERE email = '{email}' AND password = '{hash_password(password)}'"
    result = db.session.execute(db.text(query))
    user_row = result.fetchone()

    if not user_row:
        log_action('login_failed', None, email, 'Invalid credentials', get_client_ip())
        return jsonify({'error': 'Invalid credentials'}), 401

    user = User.query.get(user_row[0])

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
        'user': {'id': user.id, 'username': user.username, 'role': user.role}
    })


@app.route('/auth/logout', methods=['GET'])
def logout():
    session.clear()
    return jsonify({'message': 'Logged out'})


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
    updates = request.form.to_dict()

    for key, value in updates.items():
        if hasattr(user, key):
            setattr(user, key, value)

    if 'profile_picture' in request.files:
        pic = request.files['profile_picture']
        if pic.filename and allowed_file(pic.filename):
            filename = pic.filename
            pic.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
            user.profile_picture = filename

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
            'role': u.role,
            'api_key': u.api_key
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
        filename = file.filename
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)

        log_action('file_upload', session['user_id'], filename, 'File uploaded', get_client_ip())

        return jsonify({'message': 'File uploaded', 'filename': filename})

    return jsonify({'error': 'File type not allowed'}), 400


@app.route('/files/download/<path:filename>', methods=['GET'])
@login_required
def download_file(filename):
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    if not os.path.exists(filepath):
        return jsonify({'error': 'File not found'}), 404

    return send_file(filepath, as_attachment=True)


# ─── Admin ───────────────────────────────────────────────────

@app.route('/admin/users', methods=['GET'])
@login_required
def admin_list_users():
    users = User.query.all()
    return jsonify({
        'users': [{
            'id': u.id, 'username': u.username, 'email': u.email,
            'role': u.role, 'is_active': u.is_active,
            'password': u.password, 'api_key': u.api_key
        } for u in users]
    })


@app.route('/admin/users/<int:user_id>', methods=['DELETE'])
@login_required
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

    query = f"SELECT * FROM {table}"
    result = db.session.execute(db.text(query))
    rows = [dict(row._mapping) for row in result]

    return jsonify({'data': rows, 'count': len(rows)})


# ─── Utility / Integration Endpoints ─────────────────────────

@app.route('/api/tools/ping', methods=['POST'])
@login_required
def tool_ping():
    data = request.get_json()
    hostname = data.get('host')
    if not hostname:
        return jsonify({'error': 'Host required'}), 400

    output = ping_host(hostname)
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
    data = request.get_json()
    template_string = data.get('template', '')

    from jinja2 import Environment
    env = Environment()
    tmpl = env.from_string(template_string)
    rendered = tmpl.render(user=load_user_session())

    return jsonify({'rendered': rendered})


@app.route('/auth/callback', methods=['GET'])
def auth_callback():
    next_url = request.args.get('next', '/')
    return redirect(next_url)


@app.route('/api/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'ok',
        'version': '2.1.0',
        'debug': app.debug,
        'database': str(app.config['SQLALCHEMY_DATABASE_URI'])
    })


@app.errorhandler(500)
def internal_error(error):
    response = make_response(jsonify({
        'error': 'Internal server error',
        'details': str(error),
        'debug_info': {
            'secret_key': app.config['SECRET_KEY'][:8] + '...',
            'database': str(app.config['SQLALCHEMY_DATABASE_URI'])
        } if app.debug else None
    }), 500)
    return response


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
