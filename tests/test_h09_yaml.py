"""
H-09 — Unsafe YAML Deserialization regression tests.

Old: yaml.load(s, Loader=yaml.FullLoader). FullLoader processes
!!python/object/* tags. Historically RCE (CVE-2020-1747, CVE-2020-14343);
PyYAML 6.0.1 patched known gadgets but the primitive remained.

Fix: yaml.safe_load. Constructs only {dict, list, str, int, float, bool, None}.
Any !!python/* tag raises ConstructorError.
"""
import ast
import pathlib
import pytest
import yaml
from utils import load_yaml_config


# ─── Python-object tags are rejected ─────────────────────────────────────────

@pytest.mark.parametrize("payload", [
    # Classic RCE gadgets (blocked in 6.0.1 FullLoader but not in older)
    '!!python/object/apply:os.system ["echo pwned > /tmp/h09_marker"]',
    '!!python/object/new:os.system ["id"]',
    '!!python/object/apply:subprocess.check_output [["whoami"]]',
    # Object instantiation
    '!!python/object:builtins.range [1, 10]',
    '!!python/name:os.system',
    '!!python/module:os',
    # Tuple (safe_load doesn't support tuples — proves we're on safe_load)
    '!!python/tuple [1, 2, 3]',
])
def test_python_tag_raises(payload):
    """safe_load raises ConstructorError on any !!python/* tag. No
    execution, no instantiation — the parse fails."""
    with pytest.raises(yaml.constructor.ConstructorError):
        load_yaml_config(payload)


def test_rce_gadget_does_not_execute(tmp_path):
    """
    Belt-and-braces: even if the exception type changed, prove the side
    effect never happened. We target a tmp marker file and assert it was
    never created.
    """
    marker = tmp_path / 'h09_yaml_pwned'
    assert not marker.exists()

    payload = f'!!python/object/apply:os.system ["touch {marker}"]'
    try:
        load_yaml_config(payload)
    except Exception:
        pass  # expected

    assert not marker.exists(), \
        "YAML gadget executed — yaml.safe_load is not in use!"


# ─── Plain YAML still loads ──────────────────────────────────────────────────

def test_plain_dict():
    result = load_yaml_config('key: value\nother: 42')
    assert result == {'key': 'value', 'other': 42}


def test_nested_structure():
    doc = '''
database:
  host: db.internal
  port: 5432
  replicas:
    - db-r1.internal
    - db-r2.internal
features:
  dark_mode: true
  beta: false
threshold: 3.14
nothing: null
'''
    result = load_yaml_config(doc)
    assert result == {
        'database': {
            'host': 'db.internal',
            'port': 5432,
            'replicas': ['db-r1.internal', 'db-r2.internal'],
        },
        'features': {'dark_mode': True, 'beta': False},
        'threshold': 3.14,
        'nothing': None,
    }


def test_only_safe_types_returned():
    """Walk a loaded structure and assert every value is a safe type.
    No tuples, no sets, no custom objects."""
    doc = '''
a: 1
b: 1.5
c: text
d: true
e: null
f: [1, 2, 3]
g: {nested: dict}
'''
    result = load_yaml_config(doc)
    safe = (dict, list, str, int, float, bool, type(None))

    def walk(v):
        assert isinstance(v, safe), f"unsafe type {type(v)} in result"
        if isinstance(v, dict):
            for k, val in v.items():
                walk(k)
                walk(val)
        elif isinstance(v, list):
            for item in v:
                walk(item)

    walk(result)


def test_empty_yaml():
    assert load_yaml_config('') is None
    assert load_yaml_config('# just a comment') is None


# ─── Route integration ───────────────────────────────────────────────────────

def test_route_rejects_gadget(logged_in_client, tmp_path):
    marker = tmp_path / 'route_marker'
    resp = logged_in_client.post(
        '/api/import/yaml',
        data=f'!!python/object/apply:os.system ["touch {marker}"]',
        content_type='text/yaml',
    )
    # ConstructorError is caught by the route → 400
    assert resp.status_code == 400
    assert 'Import failed' in resp.get_json()['error']
    assert not marker.exists()


def test_route_accepts_plain_yaml(logged_in_client):
    resp = logged_in_client.post(
        '/api/import/yaml',
        data='setting: value\nlimit: 100',
        content_type='text/yaml',
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['message'] == 'Configuration loaded'
    assert 'setting' in body['config']


# ─── Source guard: only safe_load is used ────────────────────────────────────

def test_only_safe_load_in_utils():
    """
    Find every yaml.load / yaml.*_load call in utils.py. The ONLY
    acceptable form is yaml.safe_load. Any other loader (FullLoader,
    Loader, UnsafeLoader, yaml.load with explicit Loader=) fails this.
    """
    src = pathlib.Path(__file__).parent.parent / 'utils.py'
    tree = ast.parse(src.read_text())

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        # yaml.load(...) — forbidden regardless of Loader kwarg
        if (isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == 'yaml'
                and node.func.attr == 'load'):
            pytest.fail(f"yaml.load() at utils.py:{node.lineno} — use safe_load")
        # yaml.full_load / yaml.unsafe_load
        if (isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == 'yaml'
                and node.func.attr in ('full_load', 'unsafe_load')):
            pytest.fail(
                f"yaml.{node.func.attr}() at utils.py:{node.lineno} — "
                f"use safe_load"
            )
