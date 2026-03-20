"""
H-01 / H-02 — Path Traversal (download + upload) regression tests.

DOWNLOAD (H-01): <path:filename> converter + raw os.path.join let
`../../config.py` escape UPLOAD_FOLDER → read SECRET_KEY → C-04 RCE chain.
Fix: <string:> converter (rejects `/` at routing) + safe_join (None on escape).

UPLOAD (H-02): raw file.filename + useless `'.' in filename` check let
`filename=../templates/profile.html` overwrite Jinja templates → SSTI → RCE.
Fix: real ext allowlist + secure_filename + UUID server-generated name.
"""
import io
import os
import pathlib
import re
import pytest
from models import db


UUID_HEX_RE = re.compile(r'^[0-9a-f]{32}\.[a-z0-9]+$')


@pytest.fixture
def upload_dir(app, tmp_path):
    """Point UPLOAD_FOLDER at a tmpdir so we can safely test real writes."""
    original = app.config['UPLOAD_FOLDER']
    app.config['UPLOAD_FOLDER'] = str(tmp_path)
    yield tmp_path
    app.config['UPLOAD_FOLDER'] = original


# ═════════════════════════════ H-01 DOWNLOAD ═════════════════════════════════

@pytest.mark.parametrize("traversal_path", [
    "../config.py",
    "../../config.py",
    "../../../etc/passwd",
    "..%2F..%2Fconfig.py",               # URL-encoded
    "..%2f..%2fconfig.py",
    "..%252F..%252Fconfig.py",           # double-encoded
    "....//....//config.py",             # non-standard but filter-evading
    "subdir/../../config.py",
])
def test_download_traversal_rejected(logged_in_client, upload_dir,
                                      traversal_path):
    """
    <string:> converter refuses `/` entirely → 404 at routing layer.
    URL-encoded `%2F` is decoded by Werkzeug BEFORE converter matching, so
    it is also caught. What actually reaches the handler is only flat names.
    """
    resp = logged_in_client.get(f'/files/download/{traversal_path}')
    assert resp.status_code == 404
    # Response body must never contain file contents
    assert b'SECRET_KEY' not in resp.data
    assert b'root:' not in resp.data


def test_download_cannot_read_config(logged_in_client, upload_dir):
    """Explicit check: config.py sits at ../config.py relative to uploads.
    Even knowing the exact depth, it is unreachable."""
    # Try every reasonable depth
    for depth in range(1, 6):
        path = '/'.join(['..'] * depth) + '/config.py'
        resp = logged_in_client.get(f'/files/download/{path}')
        assert resp.status_code == 404
        assert b'SECRET_KEY' not in resp.data
        assert b'TASKMANAGER' not in resp.data


def test_download_safe_join_rejects_flat_dotdot(logged_in_client, upload_dir):
    """
    Even if a traversal fragment somehow reached the handler as a flat
    string (no slash), safe_join should still reject `..` as a filename.
    We test by putting a file one level up and trying `..` — which the
    <string:> converter DOES allow (no slash in it).
    """
    # Create a marker file in the PARENT of upload_dir
    parent_marker = upload_dir.parent / 'h01_parent_marker.txt'
    parent_marker.write_text('should not be reachable')
    try:
        resp = logged_in_client.get('/files/download/..')
        assert resp.status_code == 404
        assert b'should not be reachable' not in resp.data
    finally:
        if parent_marker.exists():
            parent_marker.unlink()


def test_download_legitimate_file_works(logged_in_client, upload_dir):
    """Happy path: a file that actually lives in UPLOAD_FOLDER is served."""
    (upload_dir / 'legit.txt').write_text('hello from a real file')

    resp = logged_in_client.get('/files/download/legit.txt')
    assert resp.status_code == 200
    assert resp.data == b'hello from a real file'
    # as_attachment=True sets Content-Disposition
    assert 'attachment' in resp.headers.get('Content-Disposition', '')


def test_download_nonexistent_is_404(logged_in_client, upload_dir):
    resp = logged_in_client.get('/files/download/ghost.txt')
    assert resp.status_code == 404


def test_download_requires_auth(client, upload_dir):
    resp = client.get('/files/download/anything.txt')
    assert resp.status_code == 302


# ═════════════════════════════ H-02 UPLOAD ═══════════════════════════════════

@pytest.mark.parametrize("malicious_filename", [
    "../templates/profile.html",
    "../../app.py",
    "../../../etc/passwd",
    "../config.py",
    "..\\..\\windows\\system.ini",       # Windows separator
    "subdir/../../../config.py",
])
def test_upload_traversal_neutralised(logged_in_client, upload_dir,
                                       malicious_filename):
    """
    The file is either rejected (bad extension) OR saved under a UUID name
    inside upload_dir. It NEVER lands outside upload_dir, and the client
    filename NEVER appears on disk.
    """
    payload = io.BytesIO(b'{{ evil template }}')
    resp = logged_in_client.post('/files/upload', data={
        'file': (payload, malicious_filename)
    }, content_type='multipart/form-data')

    # Nothing was written outside upload_dir. Walk the parent and check
    # no file containing our payload exists there.
    parent = upload_dir.parent
    for entry in parent.iterdir():
        if entry.is_file():
            assert b'{{ evil template }}' not in entry.read_bytes(), \
                f"payload escaped to {entry}!"

    # The project's actual templates/ directory was not touched
    real_profile = pathlib.Path(__file__).parent.parent / 'templates' / 'profile.html'
    assert b'{{ evil template }}' not in real_profile.read_bytes()

    # If the upload was accepted (valid extension after sanitization), the
    # returned filename must be a UUID.ext — never the client's string
    if resp.status_code == 200:
        stored = resp.get_json()['filename']
        assert UUID_HEX_RE.fullmatch(stored), \
            f"stored name {stored!r} is not UUID.ext"
        assert '..' not in stored
        assert '/' not in stored
        assert '\\' not in stored
        # And it actually exists inside upload_dir, nowhere else
        assert (upload_dir / stored).is_file()


@pytest.mark.parametrize("bad_ext", [
    "shell.php", "x.py", "evil.sh", "run.exe", "a.jsp",
    "x.phtml", ".bashrc", "noext", "double.tar.gz.php",
])
def test_upload_rejects_disallowed_extensions(logged_in_client, upload_dir,
                                               bad_ext):
    resp = logged_in_client.post('/files/upload', data={
        'file': (io.BytesIO(b'x'), bad_ext)
    }, content_type='multipart/form-data')
    assert resp.status_code == 400
    assert resp.get_json()['error'] == 'File type not allowed'
    # Nothing was written
    assert list(upload_dir.iterdir()) == []


@pytest.mark.parametrize("good_ext", [
    "report.pdf", "photo.png", "photo.JPG", "data.csv",
    "notes.txt", "sheet.xlsx",
])
def test_upload_accepts_allowed_extensions(logged_in_client, upload_dir,
                                            good_ext):
    resp = logged_in_client.post('/files/upload', data={
        'file': (io.BytesIO(b'real content'), good_ext)
    }, content_type='multipart/form-data')
    assert resp.status_code == 200
    stored = resp.get_json()['filename']
    assert UUID_HEX_RE.fullmatch(stored)
    # Extension is preserved (lowercased)
    expected_ext = good_ext.rsplit('.', 1)[1].lower()
    assert stored.endswith(f'.{expected_ext}')
    # Content intact
    assert (upload_dir / stored).read_bytes() == b'real content'


def test_upload_then_download_roundtrip(logged_in_client, upload_dir):
    """End-to-end: upload under server name → download by that name."""
    up = logged_in_client.post('/files/upload', data={
        'file': (io.BytesIO(b'roundtrip payload'), 'test.pdf')
    }, content_type='multipart/form-data')
    assert up.status_code == 200
    stored = up.get_json()['filename']

    down = logged_in_client.get(f'/files/download/{stored}')
    assert down.status_code == 200
    assert down.data == b'roundtrip payload'


def test_upload_client_name_never_on_disk(logged_in_client, upload_dir):
    """The attacker should not be able to control ANY part of the on-disk
    name except the extension. `admin_backup_real.pdf` must not produce a
    file containing `admin` anywhere."""
    logged_in_client.post('/files/upload', data={
        'file': (io.BytesIO(b'x'), 'admin_backup_real.pdf')
    }, content_type='multipart/form-data')

    for f in upload_dir.iterdir():
        assert 'admin' not in f.name
        assert 'backup' not in f.name


# ─── allowed_file() unit tests ───────────────────────────────────────────────

def test_allowed_file_logic():
    from utils import allowed_file
    assert allowed_file('x.pdf') is True
    assert allowed_file('x.PDF') is True       # case-insensitive
    assert allowed_file('x.php') is False
    assert allowed_file('x') is False          # no ext
    assert allowed_file('') is False
    assert allowed_file('.bashrc') is False    # hidden file, ext = 'bashrc'
    assert allowed_file('x.tar.gz') is False   # gz not in allowlist
    assert allowed_file('../x.pdf') is True    # ext is pdf; traversal is
                                               # handled by the route, not
                                               # this helper
