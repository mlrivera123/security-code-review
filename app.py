import os
import uuid
from flask import (
    Flask, request, jsonify, session, redirect,
    url_for, render_template, send_file, make_response, abort
)
from flask_login import LoginManager
from werkzeug.utils import secure_filename, safe_join
from models import db, User, Task, Comment, AuditLog
from auth import (
    login_required, admin_required, api_key_required,
    hash_password, check_password, generate_reset_token,
    generate_api_key, save_user_session, log_action
)
from utils import (
    ping_host, fetch_url, parse_xml_import,
    load_yaml_config, get_client_ip, allowed_file,
    is_safe_redirect_target,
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

    # ─── SECURITY: SQL Injection / Authentication Bypass ─────────────────────
    #
    # [C-01 FIX] The previous implementation built the query with an f-string:
    #
    #     f"SELECT * FROM users WHERE email = '{email}' AND password = '{...}'"
    #
    # Because `email` was interpolated verbatim, submitting
    #     email = "' OR 1=1 --"
    # rewrote the WHERE clause to a tautology, commented out the password
    # check, and returned the first row in the users table — typically the
    # seed admin. That is a complete, unauthenticated authentication bypass.
    #
    # The fix uses the ORM's query builder, which parameterises under the
    # hood, and moves the password comparison into Python so the database
    # never sees credential material in a WHERE clause at all. We also
    # check the password *before* the account-active flag so the two
    # failure modes return an identical 401 — no user-enumeration oracle.
    #
    user = User.query.filter_by(email=email).first()
    if user is None or not check_password(user.password, password):
        log_action('login_failed', None, email, 'Invalid credentials', get_client_ip())
        return jsonify({'error': 'Invalid credentials'}), 401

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

        # ─── SECURITY: Host Header Injection ─────────────────────────────────
        #
        # [H-07 FIX] Previously:
        #     reset_host = request.headers.get('Host')
        #     reset_link = f"http://{reset_host}/auth/reset-confirm?..."
        #
        # The Host header is fully attacker-controlled. Attacker requests a
        # reset FOR THE VICTIM with `Host: attacker.com`; the email sent to
        # the victim contains a link pointing at attacker.com with the real
        # token embedded. Victim clicks → token lands in attacker's access
        # log → attacker completes the reset. Zero inbox access required.
        #
        # Any absolute URL that leaves the app must come from server config,
        # never from request metadata. BASE_URL is set once at deploy time.
        #
        reset_link = (
            f"{app.config['BASE_URL']}/auth/reset-confirm"
            f"?token={token}&email={email}"
        )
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


# ─── SECURITY: Mass Assignment & IDOR ────────────────────────────────────────
#
# [C-06 FIX] The previous profile-update handler had two independent flaws
# that combined into a one-request privilege escalation:
#
#   1. IDOR — it trusted the <user_id> path parameter and never compared it
#      to session['user_id']. Any authenticated user could edit any account.
#
#   2. Mass assignment — it iterated request.form and called
#      setattr(user, key, value) on every field that happened to exist on
#      the User model. That model has columns named `role`, `password`,
#      `api_key`, `is_active`, and `reset_token`. Posting `role=admin`
#      promoted the caller. Posting `password=<md5>` silently took over any
#      target account.
#
# The fix enforces ownership and restricts writes to an explicit allowlist
# of genuinely user-editable fields. The allowlist is defined at module
# scope so adding a new editable field is a deliberate one-line change
# rather than an implicit side effect of adding a column.
#
PROFILE_EDITABLE_FIELDS = frozenset({'bio', 'preferences'})


@app.route('/profile/<int:user_id>', methods=['POST'])
@login_required
def update_profile(user_id):
    # Ownership check — you may only edit yourself. Admin-driven edits of
    # other accounts must go through a separate, admin-gated route.
    if session['user_id'] != user_id:
        abort(403)

    user = User.query.get_or_404(user_id)

    # Allowlist: only fields we explicitly permit are ever touched.
    # Intersection-before-setattr means unknown or privileged form keys
    # are silently ignored rather than raising — the attacker learns
    # nothing about which column names exist.
    for key in PROFILE_EDITABLE_FIELDS & request.form.keys():
        setattr(user, key, request.form[key])

    if 'profile_picture' in request.files:
        pic = request.files['profile_picture']
        # [H-02 FIX] Same traversal/extension hardening as /files/upload
        # below — see that handler for the full rationale. Profile pictures
        # get a tighter extension set: images only.
        if pic.filename and allowed_file(pic.filename):
            safe_original = secure_filename(pic.filename)
            ext = safe_original.rsplit('.', 1)[1].lower()
            if ext in {'png', 'jpg', 'jpeg', 'gif'}:
                stored_name = f"pfp_{user.id}_{uuid.uuid4().hex}.{ext}"
                pic.save(os.path.join(app.config['UPLOAD_FOLDER'], stored_name))
                user.profile_picture = stored_name

    db.session.commit()
    log_action('profile_update', session['user_id'], f'user:{user_id}', 'Profile updated', get_client_ip())

    return jsonify({'message': 'Profile updated'})


@app.route('/api/users', methods=['GET'])
@login_required
def list_users():
    # [C-07 FIX] Previously leaked every user's api_key to any logged-in
    # caller. An API key is a bearer credential — exposing it is equivalent
    # to exposing a password. Directory listings only need identity fields.
    users = User.query.all()
    return jsonify({
        'users': [{
            'id': u.id,
            'username': u.username,
            'email': u.email,
            'role': u.role,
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


# [C-06 FIX] Same mass-assignment pattern as the profile handler: the old
# code setattr'd every JSON key that matched a column name, which let a
# caller rewrite `created_by` (forge provenance) or `id` (primary-key chaos).
# We restrict to the fields a collaborator legitimately edits during a
# task's lifecycle. Ownership semantics for tasks are intentionally looser
# than for profiles — any team member may update any task — so we do not
# add a creator/assignee gate here; that is a product decision, not a
# security regression.
TASK_EDITABLE_FIELDS = frozenset({
    'title', 'description', 'status', 'priority', 'assigned_to', 'due_date',
})


@app.route('/tasks/<int:task_id>', methods=['PUT'])
@login_required
def update_task(task_id):
    task = Task.query.get_or_404(task_id)
    data = request.get_json() or {}

    for key in TASK_EDITABLE_FIELDS & data.keys():
        setattr(task, key, data[key])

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

# ─── SECURITY: Path Traversal on Upload ──────────────────────────────────────
#
# [H-02 FIX] The previous handler saved the RAW client filename:
#
#     filename = file.filename
#     file.save(os.path.join(UPLOAD_FOLDER, filename))
#
# os.path.join does NOT resolve `..` — it just concatenates. A filename of
# `../templates/profile.html` produces `uploads/../templates/profile.html`,
# and the OS resolves the `..` at open() time. With debug-mode auto-reload
# on, overwriting a template or a .py file was instant RCE.
#
# The old allowed_file() check was `'.' in filename` — it accepted anything
# with a dot anywhere, including `../../x`.
#
# Three-layer fix, each sufficient on its own:
#
#   1. Real extension allowlist (utils.ALLOWED_UPLOAD_EXTENSIONS). `shell.php`,
#      `x.py`, `.bashrc` all rejected.
#
#   2. secure_filename() strips path separators, leading dots, and
#      non-portable characters. `../../evil.txt` → `evil.txt`. But we
#      only use this to safely extract the EXTENSION, because:
#
#   3. Server-generated filenames. The client never controls the on-disk
#      name. Even if secure_filename had a bypass, a UUID cannot traverse.
#      We return the stored name so clients can construct download URLs;
#      the original name is logged for audit.
#
@app.route('/files/upload', methods=['POST'])
@login_required
def upload_file():
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    if not file.filename:
        return jsonify({'error': 'No file selected'}), 400

    if not allowed_file(file.filename):
        return jsonify({'error': 'File type not allowed'}), 400

    # secure_filename sanitizes; we use its output only to extract the
    # extension. If sanitization produced something with no extension
    # (e.g. input was `....`), reject.
    safe_original = secure_filename(file.filename)
    if '.' not in safe_original:
        return jsonify({'error': 'File type not allowed'}), 400
    ext = safe_original.rsplit('.', 1)[1].lower()

    # The on-disk name is ours, not the client's.
    stored_name = f"{uuid.uuid4().hex}.{ext}"
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], stored_name)
    file.save(filepath)

    log_action(
        'file_upload', session['user_id'], stored_name,
        f'Uploaded (original: {safe_original})', get_client_ip()
    )

    return jsonify({'message': 'File uploaded', 'filename': stored_name})


# ─── SECURITY: Path Traversal on Download ────────────────────────────────────
#
# [H-01 FIX] Two flaws compounded. The <path:filename> URL converter
# accepts slashes, so `/files/download/../../config.py` is a valid route
# match with filename = `../../config.py`. Then os.path.join(UPLOAD_FOLDER,
# '../../config.py') concatenates without resolving, and send_file happily
# opens whatever the OS resolves that to.
#
# That read config.py → SECRET_KEY → forge session cookies → C-04 RCE.
# Or read the entire SQLite database file directly. Or /etc/shadow.
#
# Fix:
#   - <string:filename> converter — rejects `/` at the routing layer, so
#     `../` cannot even arrive here (404 before the handler runs).
#   - werkzeug.safe_join — returns None if the resolved path would escape
#     the base directory. Defense in depth for URL-encoded separators,
#     null bytes, and platform-specific path oddities.
#   - os.path.isfile, not os.path.exists — refuse to serve directories.
#
@app.route('/files/download/<string:filename>', methods=['GET'])
@login_required
def download_file(filename):
    filepath = safe_join(app.config['UPLOAD_FOLDER'], filename)
    if filepath is None or not os.path.isfile(filepath):
        return jsonify({'error': 'File not found'}), 404

    return send_file(filepath, as_attachment=True)


# ─── Admin ───────────────────────────────────────────────────

# ─── SECURITY: Admin Route Authorization ─────────────────────────────────────
#
# [C-07 FIX] All three routes below were decorated with @login_required
# instead of @admin_required. That meant any self-registered user could:
#
#   - GET  /admin/users      → dump every MD5 password hash and API key
#   - DELETE /admin/users/1  → delete the admin account
#   - GET  /admin/audit-log  → reconnaissance on internal activity
#
# The decorator swap closes the authorization gap. Independently, the user
# listing no longer returns `password` or `api_key`: even legitimate admins
# have no business reading credential material through the API. If an admin
# needs to rotate someone's key, build a rotate endpoint that generates a
# fresh one — never one that reads the old one back.
#
@app.route('/admin/users', methods=['GET'])
@admin_required
def admin_list_users():
    users = User.query.all()
    return jsonify({
        'users': [{
            'id': u.id, 'username': u.username, 'email': u.email,
            'role': u.role, 'is_active': u.is_active,
            'created_at': u.created_at.isoformat() if u.created_at else None,
        } for u in users]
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
@admin_required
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


# ─── SECURITY: SQL Injection via Table Identifier ────────────────────────────
#
# [C-08 FIX] The old code interpolated the `table` query parameter straight
# into the FROM clause:
#
#     f"SELECT * FROM {table}"
#
# Bind parameters cannot stand in for identifiers (table/column names) in
# SQL — only for values — so the usual "just parameterise it" advice does
# not apply here. The *only* safe pattern for dynamic identifiers is a
# hardcoded allowlist: user input selects from a fixed set, and the string
# that reaches the query is one we wrote ourselves.
#
# Without this, `?table=users;DROP TABLE audit_logs;--` drops the audit
# trail. `?table=sqlite_master` enumerates the full schema. Even though
# this route is admin-gated, defense-in-depth matters: a compromised or
# malicious admin account should not get arbitrary SQL, and C-06 showed
# that gaining admin used to be trivial.
#
# `users` is deliberately excluded — exporting credential columns through
# a generic dump endpoint is never appropriate.
#
EXPORTABLE_TABLES = frozenset({'tasks', 'comments', 'audit_logs'})


@app.route('/admin/export', methods=['GET'])
@admin_required
def admin_export():
    export_format = request.args.get('format', 'json')
    table = request.args.get('table', 'tasks')

    if table not in EXPORTABLE_TABLES:
        abort(400, description='table not exportable')

    # Safe: `table` is now guaranteed to be one of three literal strings
    # we defined above. No user-controlled bytes reach the query.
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

    # [C-03 FIX] ping_host now raises ValueError on any input outside the
    # hostname/IP character allowlist. Catch it here and return 400 so the
    # subprocess is never spawned for malformed input. See utils.ping_host
    # for the full rationale.
    try:
        output = ping_host(hostname)
    except ValueError:
        return jsonify({'error': 'Invalid host'}), 400
    return jsonify({'result': output})


@app.route('/api/tools/fetch-url', methods=['POST'])
@login_required
def tool_fetch_url():
    data = request.get_json()
    url = data.get('url')
    if not url:
        return jsonify({'error': 'URL required'}), 400

    # [H-04 FIX] fetch_url now validates scheme/host/resolved-IP before
    # connecting. Validation failure raises ValueError; we return 400 with
    # a GENERIC message — echoing the specific reason would let an attacker
    # distinguish "host not in allowlist" from "host resolves to private
    # IP", which is itself an oracle for internal-network topology.
    # See utils.fetch_url for the full layered defense.
    try:
        result = fetch_url(url)
    except ValueError:
        return jsonify({'error': 'URL not permitted'}), 400
    except Exception:
        return jsonify({'error': 'Fetch failed'}), 502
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


# ─── SECURITY: Server-Side Template Injection ────────────────────────────────
#
# [C-02 FIX] The previous /api/render-template endpoint accepted an arbitrary
# string from the request body and handed it to Jinja2's Environment as
# *template source code*. Jinja2 templates are a Turing-complete language
# with full access to Python's object model. The payload
#
#     {{ cycler.__init__.__globals__.os.popen('id').read() }}
#
# walks from a default Jinja global (`cycler`) to the `os` module and spawns
# a shell. That is arbitrary code execution as the application user.
#
# There is no safe way to compile attacker-supplied text as a template.
# Jinja2's SandboxedEnvironment blocks the obvious attribute-walk gadgets
# but has been bypassed repeatedly; it is a speed bump, not a boundary.
# The endpoint served no documented product purpose, so we remove it
# outright and return 410 Gone so any existing API client fails loudly
# rather than silently. If a future feature genuinely needs user-authored
# formatting, use a purpose-built restricted DSL (e.g. str.format with a
# fixed field set), never a general-purpose template engine.
#
@app.route('/api/render-template', methods=['POST'])
@login_required
def render_custom_template():
    return jsonify({
        'error': 'This endpoint has been removed. Rendering user-supplied '
                 'template source is inherently unsafe.'
    }), 410


@app.route('/auth/callback', methods=['GET'])
def auth_callback():
    # ─── SECURITY: Open Redirect ─────────────────────────────────────────────
    #
    # [H-08 FIX] Previously `redirect(request.args.get('next'))` with no
    # validation. An attacker distributes:
    #
    #   https://tasks.company.com/auth/callback?next=https://evil.com/login
    #
    # The link IS the real domain — passes hover-check, passes corporate
    # link scanners, passes email filters. Victim lands on attacker's clone
    # of the login page and types their password.
    #
    # is_safe_redirect_target (utils.py) resolves the candidate against the
    # current origin and accepts only same-netloc http/https results. That
    # correctly handles:
    #   /tasks                 → same origin → allowed
    #   https://evil.com       → different netloc → rejected
    #   //evil.com             → protocol-relative → different netloc → rejected
    #   javascript:alert(1)    → scheme not http/https → rejected
    #   /\evil.com             → backslash variant → rejected
    #
    # Rejected targets fall through to `/` — fail closed to the home page.
    #
    next_url = request.args.get('next', '/')
    if not is_safe_redirect_target(next_url):
        next_url = '/'
    return redirect(next_url)


@app.route('/api/health', methods=['GET'])
def health_check():
    # [C-05 FIX] Previously exposed the full SQLALCHEMY_DATABASE_URI to
    # unauthenticated callers. A production URI is typically of the form
    # `postgresql://user:password@host/db` — that is a credential leak.
    # Health checks exist to answer "is the process alive?" and nothing
    # more. If a load balancer needs a DB-connectivity signal, add it as
    # a boolean probe result, never by echoing config.
    return jsonify({'status': 'ok', 'version': '2.1.0'})


@app.errorhandler(500)
def internal_error(error):
    # [C-05 FIX] Previously leaked SECRET_KEY[:8] and the DB URI in the
    # response body whenever app.debug was true. Eight characters of the
    # signing key reduces the brute-force space from infeasible to
    # tractable, and the DB URI is a credential on its own. Error detail
    # belongs in server logs (where it is access-controlled), never in
    # client-facing responses. We log the exception server-side and
    # return a static payload regardless of debug state.
    app.logger.exception('Unhandled server error')
    return make_response(jsonify({'error': 'Internal server error'}), 500)


if __name__ == '__main__':
    # [C-05 FIX] Previously hardcoded host='0.0.0.0', debug=True. Binding
    # to all interfaces plus Werkzeug's debugger is an interactive Python
    # shell reachable from the network once the PIN is derived (the PIN
    # inputs — MAC, machine-id, username — were themselves readable via
    # the SSRF and XXE bugs in this app).
    #
    # This entry point is for local development only; production must run
    # under gunicorn/uwsgi behind a reverse proxy. We bind to loopback by
    # default and inherit the debug flag from config (env-controlled,
    # default False).
    host = os.environ.get('TASKMANAGER_HOST', '127.0.0.1')
    port = int(os.environ.get('TASKMANAGER_PORT', '5000'))
    app.run(host=host, port=port, debug=app.config['DEBUG'])
