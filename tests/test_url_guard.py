"""Unit tests for the SSRF guard (Fix 4a).

Covers scheme validation, literal-IP rejection across every disallowed
range, and DNS-based hostname resolution (mocked — no real network calls,
per testing-quality.md).
"""

from __future__ import annotations

import socket

import pytest

from api.security.url_guard import (
    SSRFValidationError,
    _is_disallowed_ip,
    _resolve_all,
    _validate_sync,
    validate_public_url,
)


# ---------------------------------------------------------------------------
# Scheme validation
# ---------------------------------------------------------------------------


class TestSchemeValidation:
    """Only http/https are permitted."""

    def test_https_scheme_allowed(self) -> None:
        _validate_sync("https://93.184.216.34/path")  # does not raise

    def test_http_scheme_allowed(self) -> None:
        _validate_sync("http://93.184.216.34/path")  # does not raise

    @pytest.mark.parametrize(
        "url",
        [
            "ftp://93.184.216.34/file",
            "file:///etc/passwd",
            "gopher://93.184.216.34/",
            "javascript:alert(1)",
        ],
    )
    def test_disallowed_scheme_rejected(self, url: str) -> None:
        with pytest.raises(SSRFValidationError, match="scheme"):
            _validate_sync(url)

    def test_missing_hostname_rejected(self) -> None:
        with pytest.raises(SSRFValidationError, match="no hostname"):
            _validate_sync("https:///no-host-here")


# ---------------------------------------------------------------------------
# Literal IP address rejection (no DNS involved)
# ---------------------------------------------------------------------------


class TestLiteralIPRejection:
    """Every requested disallowed range is rejected using literal IPs."""

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/",  # loopback
            "http://127.55.1.2/",  # loopback range
            "http://[::1]/",  # IPv6 loopback
            "http://10.0.0.5/",  # RFC1918 private
            "http://172.16.4.4/",  # RFC1918 private
            "http://192.168.1.1/",  # RFC1918 private
            "http://[fc00::1]/",  # IPv6 ULA (private)
            "http://169.254.169.254/",  # cloud metadata (link-local)
            "http://[fe80::1]/",  # IPv6 link-local
            "http://0.0.0.0/",  # unspecified
            "http://[::]/",  # IPv6 unspecified
            "http://224.0.0.1/",  # multicast
        ],
    )
    def test_disallowed_literal_ip_rejected(self, url: str) -> None:
        with pytest.raises(SSRFValidationError, match="disallowed network"):
            _validate_sync(url)

    @pytest.mark.parametrize(
        "url",
        [
            "http://93.184.216.34/",
            "http://8.8.8.8/",
            "https://1.1.1.1/path?x=1",
        ],
    )
    def test_public_literal_ip_allowed(self, url: str) -> None:
        _validate_sync(url)  # does not raise


# ---------------------------------------------------------------------------
# _is_disallowed_ip direct coverage
# ---------------------------------------------------------------------------


class TestIsDisallowedIp:
    """Direct coverage of every branch in the range classifier."""

    def test_loopback(self) -> None:
        import ipaddress

        assert _is_disallowed_ip(ipaddress.ip_address("127.0.0.1")) is True

    def test_reserved(self) -> None:
        import ipaddress

        # 240.0.0.0/4 is IANA reserved ("Class E")
        assert _is_disallowed_ip(ipaddress.ip_address("240.0.0.1")) is True

    def test_public_address_allowed(self) -> None:
        import ipaddress

        assert _is_disallowed_ip(ipaddress.ip_address("93.184.216.34")) is False


# ---------------------------------------------------------------------------
# DNS-based hostname resolution (mocked)
# ---------------------------------------------------------------------------


class TestHostnameResolution:
    """Hostnames are resolved and EVERY returned address must be public."""

    def test_hostname_resolving_to_public_ip_allowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "api.security.url_guard.socket.getaddrinfo",
            lambda host, port: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
            ],
        )
        _validate_sync("https://docs.example.com/guide")  # does not raise

    def test_hostname_resolving_to_private_ip_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "api.security.url_guard.socket.getaddrinfo",
            lambda host, port: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 0))
            ],
        )
        with pytest.raises(SSRFValidationError, match="disallowed network"):
            _validate_sync("https://internal.attacker.test/")

    def test_hostname_with_one_private_address_among_many_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A hostname resolving to BOTH a public and a private IP must be
        rejected — ALL addresses must be public, not just the first."""
        monkeypatch.setattr(
            "api.security.url_guard.socket.getaddrinfo",
            lambda host, port: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
            ],
        )
        with pytest.raises(SSRFValidationError, match="disallowed network"):
            _validate_sync("https://multi-homed.attacker.test/")

    def test_dns_resolution_failure_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _raise(*_args: object, **_kwargs: object) -> None:
            raise socket.gaierror("nodename nor servname provided")

        monkeypatch.setattr(
            "api.security.url_guard.socket.getaddrinfo", _raise
        )
        with pytest.raises(SSRFValidationError, match="Could not resolve"):
            _validate_sync("https://does-not-resolve.invalid/")

    def test_resolve_all_returns_all_addresses(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "api.security.url_guard.socket.getaddrinfo",
            lambda host, port: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700::1", 0, 0, 0)),
            ],
        )
        addrs = _resolve_all("multi.example.com")
        assert len(addrs) == 2

    def test_resolve_all_literal_ip_skips_dns(self) -> None:
        """A literal IP is parsed directly — no getaddrinfo call needed."""
        addrs = _resolve_all("93.184.216.34")
        assert [str(a) for a in addrs] == ["93.184.216.34"]


# ---------------------------------------------------------------------------
# Async wrapper
# ---------------------------------------------------------------------------


class TestValidatePublicUrlAsync:
    """The async entry point delegates to the sync validator via a thread."""

    @pytest.mark.asyncio
    async def test_allows_public_literal_ip(self) -> None:
        await validate_public_url("https://93.184.216.34/")  # does not raise

    @pytest.mark.asyncio
    async def test_rejects_loopback_literal_ip(self) -> None:
        with pytest.raises(SSRFValidationError):
            await validate_public_url("http://127.0.0.1/admin")
