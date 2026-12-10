"""Path-traversal guard for filesystem inputs supplied by API clients.

``ProcessRequest.input_dir`` is a free-form string that is ultimately handed
to the document processor as a directory to read from. Without a guard, a
value like ``"/etc"`` or ``"../../etc"`` lets a client process arbitrary
host directories. ``resolve_within_base`` confines any candidate path to a
configured base directory, resolving ``..`` segments and symlinks so a
symlink planted under the base cannot be used to escape it.
"""

from __future__ import annotations

from pathlib import Path


class PathTraversalError(ValueError):
    """Raised when a candidate path resolves outside its allowed base directory."""


def resolve_within_base(candidate: str, base_dir: Path) -> Path:
    """Resolve *candidate* relative to *base_dir* and enforce containment.

    Args:
        candidate: Client-supplied path string. May be relative or absolute;
            both are treated as untrusted and must resolve inside *base_dir*.
        base_dir: The directory every resolved path must stay within. Does
            not need to exist yet — it is resolved lexically if absent.

    Returns:
        The fully resolved, symlink-free ``Path`` for *candidate*.

    Raises:
        PathTraversalError: If the resolved path is not contained within the
            resolved *base_dir* (covers ``..`` traversal, absolute-path
            escapes, and symlinks that point outside the base).
    """
    base_resolved = base_dir.resolve()
    # NOTE: pathlib's ``/`` operator discards the left operand entirely when
    # the right operand is absolute (e.g. Path("/base") / "/etc" == "/etc").
    # That is fine here: whichever way `candidate` was expressed, the
    # subsequent containment check below rejects anything outside the base.
    target_resolved = (base_resolved / candidate).resolve()

    if not target_resolved.is_relative_to(base_resolved):
        raise PathTraversalError(
            f"input_dir {candidate!r} resolves outside the allowed base "
            f"directory {base_resolved}"
        )

    return target_resolved
