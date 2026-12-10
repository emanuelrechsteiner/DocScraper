"""SSRF (Server-Side Request Forgery) guard for outbound HTTP(S) targets.

Validates that a URL's scheme is HTTP(S) and that every IP address the
hostname resolves to is a routable, public address — rejecting loopback,
private (RFC1918/ULA), link-local (including the ``169.254.169.254`` cloud
metadata address), unspecified, reserved, and multicast ranges.

Used before:
    - Starting a scrape job for a client-supplied ``ScrapeRequest.url``.
    - Delivering a webhook callback to a client-supplied ``webhook_url``,
      immediately before every individual POST attempt (see
      ``api.services.webhook.WebhookService``).

Honest limitation (DNS rebinding / TOCTOU):
    This guard resolves the hostname and validates the result at call time.
    Nothing in stdlib ``httpx``/``socket`` guarantees that the *same*
    connection later opened by the HTTP client reuses these exact resolved
    addresses — an attacker controlling DNS for the target hostname could
    swap the A/AAAA record to a private address between our check and the
    actual TCP connect (classic DNS-rebinding TOCTOU). Fully closing this
    gap requires pinning the resolved IP into the transport-level connection
    (e.g. a custom ``httpx`` transport that connects to the validated IP
    directly while still sending the original ``Host`` header), which is a
    larger change than this fix covers. We narrow the window by
    re-validating right before every delivery attempt (including retries)
    rather than validating once at submission time only.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlparse

_ALLOWED_SCHEMES = {"http", "https"}


class SSRFValidationError(ValueError):
    """Raised when a URL fails SSRF validation (bad scheme or disallowed target)."""


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return ``True`` if *ip_obj* falls in a non-public/internal range.

    Args:
        ip_obj: Parsed IPv4 or IPv6 address.

    Returns:
        ``True`` when the address is loopback, private, link-local
        (including cloud metadata endpoints), unspecified, reserved, or
        multicast — i.e. any range that should never be reachable from a
        server-side outbound request driven by user input.
    """
    return (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
        or ip_obj.is_multicast
    )


def _resolve_all(hostname: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve *hostname* to every IPv4/IPv6 address it maps to.

    Args:
        hostname: DNS hostname or a literal IP address string.

    Returns:
        List of parsed IP address objects (at least one).

    Raises:
        SSRFValidationError: If the literal IP is malformed, DNS resolution
            fails, or resolution yields no usable addresses.
    """
    try:
        return [ipaddress.ip_address(hostname)]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise SSRFValidationError(f"Could not resolve host: {hostname!r}") from exc

    addrs = [ipaddress.ip_address(info[4][0]) for info in infos]
    if not addrs:
        raise SSRFValidationError(f"No addresses resolved for host: {hostname!r}")
    return addrs


def _validate_sync(url: str) -> None:
    """Synchronous implementation of :func:`validate_public_url`.

    Args:
        url: Absolute URL string to validate.

    Raises:
        SSRFValidationError: On disallowed scheme, missing host, or any
            resolved address landing in a non-public range.
    """
    parsed = urlparse(url)
    if parsed.scheme not in _ALLOWED_SCHEMES:
        raise SSRFValidationError(
            f"Unsupported URL scheme {parsed.scheme!r}; only http/https are allowed"
        )

    hostname = parsed.hostname
    if not hostname:
        raise SSRFValidationError(f"URL has no hostname: {url!r}")

    for addr in _resolve_all(hostname):
        if _is_disallowed_ip(addr):
            raise SSRFValidationError(
                f"URL host {hostname!r} resolves to a disallowed network "
                f"address ({addr}); internal/private/metadata targets are "
                "not permitted"
            )


async def validate_public_url(url: str) -> None:
    """Assert that *url* is HTTP(S) and resolves only to public addresses.

    DNS resolution is a blocking call, so it is offloaded to a worker thread
    to avoid stalling the event loop.

    Args:
        url: Absolute URL string (scrape target or webhook callback).

    Raises:
        SSRFValidationError: See :func:`_validate_sync`.
    """
    await asyncio.to_thread(_validate_sync, url)
