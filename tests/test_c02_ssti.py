"""
C-02 — Server-Side Template Injection regression tests.

The old /api/render-template endpoint compiled the request body as Jinja2
source. Jinja2 is Turing-complete and exposes the Python object graph via
attribute access, so `{{ cycler.__init__.__globals__.os.popen('id').read() }}`
was arbitrary code execution.

The fix is removal: the route now returns 410 Gone unconditionally. These
tests prove:

  1. The route refuses ALL input — benign and malicious alike.
  2. No template engine is reachable through it (body contains no render output).
  3. The @login_required gate still works (defense in depth — even a dead
     endpoint should not be anonymously probeable).
  4. jinja2.Environment / .from_string are not imported anywhere in app source.
"""
import ast
import pathlib
import pytest


# ─── The endpoint is inert ───────────────────────────────────────────────────

@pytest.mark.parametrize("payload", [
    # Harmless
    "hello world",
    "",
    # Expression evaluation — was `49` before
    "{{ 7 * 7 }}",
    # Classic cycler gadget — was RCE before
    "{{ cycler.__init__.__globals__.os.popen('id').read() }}",
    # MRO walk variant
    "{{ ''.__class__.__mro__[1].__subclasses__() }}",
    # lipsum gadget
    "{{ lipsum.__globals__['os'].popen('whoami').read() }}",
    # joiner gadget
    "{{ joiner.__init__.__globals__.os.system('touch /tmp/pwned') }}",
    # Context-var probe — previously rendered load_user_session() output
    "{{ user }}",
])
def test_endpoint_returns_410_for_all_input(logged_in_client, payload):
    resp = logged_in_client.post(
        '/api/render-template',
        json={'template': payload},
    )
    assert resp.status_code == 410
    body = resp.get_json()
    assert 'error' in body
    # Nothing the attacker sent is reflected — constant response.
    assert 'rendered' not in body
    assert '49' not in str(body)
    assert 'uid=' not in str(body)


def test_response_body_is_constant(logged_in_client):
    """
    The response must be identical regardless of input. If it varied, an
    attacker could use it as an oracle for whether some internal code path
    was reached (e.g. a partial sandbox that sometimes errors differently).
    """
    r1 = logged_in_client.post('/api/render-template', json={'template': 'a'})
    r2 = logged_in_client.post('/api/render-template',
                               json={'template': '{{ 1/0 }}'})
    r3 = logged_in_client.post('/api/render-template', json={})
    assert r1.data == r2.data == r3.data
    assert r1.status_code == r2.status_code == r3.status_code == 410


# ─── Auth gate is still in place ─────────────────────────────────────────────

def test_login_still_required(client):
    """Even a tombstone route keeps its auth decorator. An anonymous caller
    should be bounced before ever seeing the 410."""
    resp = client.post('/api/render-template', json={'template': 'x'})
    # @login_required issues a redirect, not the 410
    assert resp.status_code == 302
    assert '/auth/login' in resp.headers.get('Location', '')


# ─── No template-compilation primitive survives anywhere in app source ───────

def test_no_jinja_environment_imported():
    """
    Belt-and-braces: parse app.py's AST and assert that jinja2's Environment
    is not imported under any alias and no .from_string attribute is called.
    This guards against the vuln being reintroduced by a future refactor
    that keeps the 410 route but adds a *new* template-rendering endpoint.
    """
    src = pathlib.Path(__file__).parent.parent / 'app.py'
    tree = ast.parse(src.read_text())

    for node in ast.walk(tree):
        # `from jinja2 import Environment` / `from jinja2 import anything`
        if isinstance(node, ast.ImportFrom) and node.module == 'jinja2':
            pytest.fail(f"app.py imports from jinja2 at line {node.lineno}")
        # `import jinja2`
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'jinja2':
                    pytest.fail(
                        f"app.py imports jinja2 at line {node.lineno}"
                    )
        # `<anything>.from_string(...)` — the compilation primitive
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'from_string'):
            pytest.fail(
                f"app.py calls .from_string() at line {node.lineno}"
            )


def test_load_user_session_no_longer_called_from_app():
    """
    load_user_session() was the old endpoint's only consumer, and it's also
    the trigger for the pickle gadget in C-04. Confirm app.py no longer
    calls it — removing the SSTI sink also removed the only live path to
    the pickle sink. (The function itself lives on in auth.py; that's C-04's
    concern.)
    """
    src = pathlib.Path(__file__).parent.parent / 'app.py'
    tree = ast.parse(src.read_text())

    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == 'load_user_session'):
            pytest.fail(
                f"app.py still calls load_user_session() at line {node.lineno}"
            )
