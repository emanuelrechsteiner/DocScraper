"""Security guard utilities shared across routers, services, and workers.

Exposes:
    - ``url_guard``: SSRF prevention for outbound HTTP(S) targets.
    - ``path_guard``: Path-traversal prevention for filesystem inputs.
"""
