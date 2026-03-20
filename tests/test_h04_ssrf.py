"""
H-04 — Server-Side Request Forgery regression tests.

Old fetch_url(): `requests.get(url)` with zero validation. The server fetched
anything from inside the trust boundary — AWS IMDS for temp credentials,
localhost services, internal admin panels.

Fix (utils.py): four layers —
  1. Scheme ∈ {http, https}
  2. Hostname ∈ FETCH_URL_ALLOWED_HOSTS (env-configured)
  3. Resolved IP not in private/loopback/link-local/reserved ranges
  4. allow_redirects=False — a whitelisted host can't 302 to internal

All validation happens BEFORE any socket opens.
"""
from unittest import mock
import pytest
import utils
from utils import fetch_url, _validate_fetch_target


@pytest.fixture
def allow_host(monkeypatch):
    """Populate the allowlist for tests that need layer 2 to pass so
    layer 3 can be exercised."""
    def _allow(*hosts):
        monkeypatch.setattr(
            utils, 'FETCH_URL_ALLOWED_HOSTS',
            frozenset(h.lower() for h in hosts)
        )
    return _allow


# ─── Layer 1: scheme allowlist ───────────────────────────────────────────────

@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "file://localhost/etc/passwd",
    "gopher://127.0.0.1:6379/_FLUSHALL",       # Redis smuggling
    "dict://127.0.0.1:11211/stat",             # Memcached
    "ftp://internal.host/",
    "ldap://127.0.0.1/",
    "javascript:alert(1)",
    "data:text/plain,hello",
    "",
    "not-a-url-at-all",
])
def test_dangerous_scheme_rejected_pre_connect(url, allow_host):
    """Scheme check fires first. No DNS lookup, no socket, no allowlist
    consultation — ValueError before any of that."""
    allow_host('127.0.0.1', 'internal.host')  # even if host would pass
    with mock.patch('utils.requests.get') as mock_get:
        with pytest.raises(ValueError):
            fetch_url(url)
        mock_get.assert_not_called()


# ─── Layer 2: hostname allowlist ─────────────────────────────────────────────

def test_empty_allowlist_rejects_everything(monkeypatch):
    """
    Default deployment with no TASKMANAGER_FETCH_ALLOWED_HOSTS → empty set
    → every host is rejected. Fail closed.
    """
    monkeypatch.setattr(utils, 'FETCH_URL_ALLOWED_HOSTS', frozenset())
    with mock.patch('utils.requests.get') as mock_get:
        with pytest.raises(ValueError, match="not in allowlist"):
            fetch_url('https://api.example.com/data')
        mock_get.assert_not_called()


@pytest.mark.parametrize("target", [
    "http://169.254.169.254/latest/meta-data/",    # AWS IMDS — the big one
    "http://metadata.google.internal/",            # GCP metadata
    "http://127.0.0.1:6379/",                      # Redis
    "http://localhost:5432/",                      # Postgres
    "http://10.0.0.5:8080/admin",                  # RFC1918
    "http://192.168.1.1/",
    "http://172.16.0.1/",
    "http://[::1]/",                               # IPv6 loopback
    "http://2852039166/",                          # 169.254.169.254 in decimal
    "http://0x7f000001/",                          # 127.0.0.1 in hex
])
def test_internal_target_not_in_allowlist(target, allow_host):
    """With a realistic allowlist (external partners only), internal
    targets fail layer 2."""
    allow_host('api.partner.com', 'hooks.slack.com')
    with mock.patch('utils.requests.get') as mock_get, \
         mock.patch('utils.socket.getaddrinfo') as mock_dns:
        with pytest.raises(ValueError):
            fetch_url(target)
        mock_get.assert_not_called()
        # DNS should not even be consulted — layer 2 fails first
        mock_dns.assert_not_called()


def test_allowlist_is_case_insensitive(allow_host):
    allow_host('api.partner.com')
    with mock.patch('utils.socket.getaddrinfo') as mock_dns:
        # DNS will be called (layer 2 passed); stub a public IP
        mock_dns.return_value = [(2, 1, 6, '', ('93.184.216.34', 0))]
        # Layer 2 must accept mixed case
        try:
            _validate_fetch_target('https://API.Partner.Com/x')
        except ValueError as e:
            pytest.fail(f"case-insensitive match failed: {e}")


# ─── Layer 3: resolved-IP range check ────────────────────────────────────────

@pytest.mark.parametrize("resolved_ip,reason", [
    ("127.0.0.1", "loopback"),
    ("127.0.0.53", "loopback (systemd-resolved)"),
    ("10.0.0.5", "RFC1918 private"),
    ("192.168.1.1", "RFC1918 private"),
    ("172.16.0.1", "RFC1918 private"),
    ("169.254.169.254", "link-local (AWS IMDS)"),
    ("169.254.1.1", "link-local"),
    ("0.0.0.0", "unspecified"),
    ("224.0.0.1", "multicast"),
    ("::1", "IPv6 loopback"),
    ("fe80::1", "IPv6 link-local"),
    ("fc00::1", "IPv6 unique-local (private)"),
    ("::ffff:169.254.169.254", "IPv4-mapped IMDS"),
])
def test_allowlisted_host_resolving_to_private_ip_rejected(
        resolved_ip, reason, allow_host):
    """
    DNS rebinding / compromised-DNS scenario: a host IS in the allowlist,
    but its DNS record points at an internal IP. Layer 3 catches this.
    """
    allow_host('evil-rebind.partner.com')

    # Stub getaddrinfo to return the dangerous IP
    import socket as sock_module
    family = sock_module.AF_INET6 if ':' in resolved_ip else sock_module.AF_INET
    with mock.patch('utils.socket.getaddrinfo') as mock_dns, \
         mock.patch('utils.requests.get') as mock_get:
        mock_dns.return_value = [(family, 1, 6, '', (resolved_ip, 0))]

        with pytest.raises(ValueError, match="non-public"):
            fetch_url('https://evil-rebind.partner.com/x')
        mock_get.assert_not_called()


def test_one_bad_ip_among_many_rejected(allow_host):
    """If a hostname has multiple A records and ANY of them is private,
    reject. Don't gamble on which one requests.get will pick."""
    allow_host('mixed.partner.com')
    with mock.patch('utils.socket.getaddrinfo') as mock_dns, \
         mock.patch('utils.requests.get') as mock_get:
        mock_dns.return_value = [
            (2, 1, 6, '', ('93.184.216.34', 0)),   # public — fine
            (2, 1, 6, '', ('127.0.0.1', 0)),        # loopback — NOT fine
        ]
        with pytest.raises(ValueError):
            fetch_url('https://mixed.partner.com/x')
        mock_get.assert_not_called()


# ─── Layer 4: redirects disabled ─────────────────────────────────────────────

def test_redirects_are_disabled(allow_host):
    """
    A whitelisted host must not be able to bounce us to an internal one
    via 302. Verify allow_redirects=False is passed.
    """
    allow_host('api.partner.com')
    with mock.patch('utils.socket.getaddrinfo') as mock_dns, \
         mock.patch('utils.requests.get') as mock_get:
        mock_dns.return_value = [(2, 1, 6, '', ('93.184.216.34', 0))]
        mock_get.return_value = mock.Mock(
            status_code=302, headers={'Location': 'http://127.0.0.1/'},
            text='')

        fetch_url('https://api.partner.com/x')

        _, kwargs = mock_get.call_args
        assert kwargs.get('allow_redirects') is False


# ─── Happy path: all four layers pass ────────────────────────────────────────

def test_legitimate_fetch_succeeds(allow_host):
    allow_host('api.partner.com')
    with mock.patch('utils.socket.getaddrinfo') as mock_dns, \
         mock.patch('utils.requests.get') as mock_get:
        mock_dns.return_value = [(2, 1, 6, '', ('93.184.216.34', 0))]
        mock_get.return_value = mock.Mock(
            status_code=200,
            headers={'Content-Type': 'application/json'},
            text='{"ok": true}',
        )

        result = fetch_url('https://api.partner.com/data')

        assert result['status'] == 200
        assert result['body'] == '{"ok": true}'
        mock_get.assert_called_once()


# ─── Route integration ───────────────────────────────────────────────────────

def test_route_returns_400_on_ssrf_attempt(logged_in_client, monkeypatch):
    monkeypatch.setattr(utils, 'FETCH_URL_ALLOWED_HOSTS', frozenset())
    with mock.patch('utils.requests.get') as mock_get:
        resp = logged_in_client.post('/api/tools/fetch-url', json={
            'url': 'http://169.254.169.254/latest/meta-data/'
        })
        assert resp.status_code == 400
        assert resp.get_json() == {'error': 'URL not permitted'}
        mock_get.assert_not_called()


def test_route_generic_error_message(logged_in_client, allow_host):
    """
    The 400 body is identical regardless of WHICH layer rejected. An
    attacker should not be able to distinguish "not in allowlist" from
    "resolves to private IP" — the latter would confirm the host exists
    and reveal internal topology.
    """
    allow_host('api.partner.com')

    # Layer 2 rejection
    r1 = logged_in_client.post('/api/tools/fetch-url',
                               json={'url': 'http://169.254.169.254/'})

    # Layer 3 rejection (allowlisted host, bad IP)
    with mock.patch('utils.socket.getaddrinfo') as mock_dns:
        mock_dns.return_value = [(2, 1, 6, '', ('127.0.0.1', 0))]
        r2 = logged_in_client.post('/api/tools/fetch-url',
                                   json={'url': 'https://api.partner.com/'})

    # Layer 1 rejection
    r3 = logged_in_client.post('/api/tools/fetch-url',
                               json={'url': 'file:///etc/passwd'})

    assert r1.status_code == r2.status_code == r3.status_code == 400
    assert r1.get_json() == r2.get_json() == r3.get_json()


def test_allowlist_env_parsing():
    """TASKMANAGER_FETCH_ALLOWED_HOSTS is comma-separated, whitespace
    tolerant, case-normalising."""
    import os
    with mock.patch.dict(os.environ, {
        'TASKMANAGER_FETCH_ALLOWED_HOSTS': ' API.Example.Com, hooks.slack.com ,  '
    }):
        result = utils._build_fetch_allowlist()
    assert result == frozenset({'api.example.com', 'hooks.slack.com'})
