"""
Tests for client IP resolution used by per-IP rate limiting.

Forwarding headers (X-Forwarded-For, X-Real-IP) are only believed when the
direct peer is a trusted proxy, so clients can't evade rate limits by sending
their own.
"""
import tempfile
from queue import Queue

import pytest

from ghost.ghost import clear_rate_limit_caches, create_app, get_client_ip_from_request


def _make_app(trusted_proxies=None, set_trusted=False):
    security = {}
    if set_trusted:
        security["trusted_proxies"] = trusted_proxies
    config = {
        "cors": {"enabled": False},
        "pushover": {"enabled": False},
        "interactions": {"cache_directory": tempfile.mkdtemp()},
        "security": security,
        "webmention_reply": {
            "enabled": True,
            "allowed_target_origins": ["https://blog.example.com"],
            "rate_limit": 2,
            "rate_limit_window_seconds": 3600,
        },
    }
    return create_app(Queue(), config=config)


def _client_ip(app, remote_addr, headers=None):
    with app.test_request_context("/", environ_base={"REMOTE_ADDR": remote_addr}, headers=headers or {}):
        return get_client_ip_from_request()


class TestDefaultTrustedProxies:
    """With no trusted_proxies configured, loopback and private peers are trusted."""

    def setup_method(self):
        self.app = _make_app()

    def test_direct_public_client_cannot_spoof_x_real_ip(self):
        assert _client_ip(self.app, "198.51.100.7", {"X-Real-IP": "1.2.3.4"}) == "198.51.100.7"

    def test_direct_public_client_cannot_spoof_x_forwarded_for(self):
        assert _client_ip(self.app, "198.51.100.7", {"X-Forwarded-For": "1.2.3.4"}) == "198.51.100.7"

    def test_private_proxy_x_real_ip_is_used(self):
        assert _client_ip(self.app, "172.18.0.5", {"X-Real-IP": "8.8.8.8"}) == "8.8.8.8"

    def test_rightmost_untrusted_forwarded_entry_is_used(self):
        # The client sent "1.2.3.4" itself; the proxy appended the real peer.
        headers = {"X-Forwarded-For": "1.2.3.4, 8.8.8.8"}
        assert _client_ip(self.app, "172.18.0.5", headers) == "8.8.8.8"

    def test_trusted_hops_are_skipped(self):
        headers = {"X-Forwarded-For": "8.8.8.8, 10.0.0.2"}
        assert _client_ip(self.app, "127.0.0.1", headers) == "8.8.8.8"

    def test_forwarded_for_preferred_over_x_real_ip(self):
        # A proxy that appends X-Forwarded-For but passes X-Real-IP through
        # unchanged must not let the client choose its key via X-Real-IP.
        headers = {"X-Forwarded-For": "8.8.8.8", "X-Real-IP": "1.2.3.4"}
        assert _client_ip(self.app, "172.18.0.5", headers) == "8.8.8.8"

    def test_malformed_forwarded_entry_stops_the_walk(self):
        headers = {"X-Forwarded-For": "1.2.3.4, garbage, 10.0.0.2"}
        assert _client_ip(self.app, "127.0.0.1", headers) == "10.0.0.2"

    def test_all_trusted_chain_returns_leftmost(self):
        headers = {"X-Forwarded-For": "192.168.1.20, 10.0.0.2"}
        assert _client_ip(self.app, "127.0.0.1", headers) == "192.168.1.20"

    def test_invalid_x_real_ip_falls_back_to_peer(self):
        assert _client_ip(self.app, "10.0.0.2", {"X-Real-IP": "not-an-ip"}) == "10.0.0.2"

    def test_ipv4_mapped_peer_is_normalized(self):
        assert _client_ip(self.app, "::ffff:203.0.113.9") == "203.0.113.9"


class TestCloudflareTunnelCaddySetup:
    """Production topology: Cloudflare Tunnel → Caddy (172.16.4.4) → POSSE.

    Caddy sets X-Real-IP and X-Forwarded-For to {header.Cf-Connecting-Ip} on the
    public routes, and adds no headers on the Ghost webhook route.
    """

    def setup_method(self):
        self.app = _make_app()

    def test_public_route_uses_cloudflare_client_ip(self):
        headers = {"X-Real-IP": "203.0.113.50", "X-Forwarded-For": "203.0.113.50"}
        assert _client_ip(self.app, "172.16.4.4", headers) == "203.0.113.50"

    def test_missing_cf_connecting_ip_falls_back_to_caddy(self):
        headers = {"X-Real-IP": "", "X-Forwarded-For": ""}
        assert _client_ip(self.app, "172.16.4.4", headers) == "172.16.4.4"

    def test_webhook_route_with_only_internal_hops(self):
        # Caddy's default X-Forwarded-For holds its own peer (cloudflared).
        assert _client_ip(self.app, "172.16.4.4", {"X-Forwarded-For": "172.16.4.7"}) == "172.16.4.7"


class TestConfiguredTrustedProxies:
    def test_empty_list_trusts_no_headers(self):
        app = _make_app(trusted_proxies=[], set_trusted=True)
        assert _client_ip(app, "127.0.0.1", {"X-Real-IP": "8.8.8.8"}) == "127.0.0.1"

    def test_explicit_proxy_is_trusted(self):
        app = _make_app(trusted_proxies=["198.51.100.0/24"], set_trusted=True)
        assert _client_ip(app, "198.51.100.7", {"X-Forwarded-For": "8.8.8.8"}) == "8.8.8.8"

    def test_explicit_list_replaces_defaults(self):
        app = _make_app(trusted_proxies=["198.51.100.0/24"], set_trusted=True)
        assert _client_ip(app, "10.0.0.2", {"X-Forwarded-For": "8.8.8.8"}) == "10.0.0.2"

    def test_invalid_entries_are_ignored(self):
        app = _make_app(trusted_proxies=["nonsense", "198.51.100.7"], set_trusted=True)
        assert _client_ip(app, "198.51.100.7", {"X-Real-IP": "8.8.8.8"}) == "8.8.8.8"


class TestReplyRateLimitNotBypassable:
    def setup_method(self):
        clear_rate_limit_caches()

    def teardown_method(self):
        clear_rate_limit_caches()

    def test_spoofed_headers_share_one_bucket(self):
        app = _make_app()
        client = app.test_client()
        statuses = []
        for i in range(4):
            response = client.post(
                "/api/webmention/reply",
                json={},
                headers={"X-Real-IP": f"1.2.3.{i}", "X-Forwarded-For": f"5.6.7.{i}"},
                environ_base={"REMOTE_ADDR": "198.51.100.7"},
            )
            statuses.append(response.status_code)
        # Limit is 2 per window: the spoofed headers must not create new buckets.
        assert statuses[2:] == [429, 429]
