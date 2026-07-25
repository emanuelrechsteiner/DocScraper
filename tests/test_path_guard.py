"""Unit tests for the path-traversal guard (Fix 4b).

Covers relative paths, ``..`` traversal, absolute-path escapes, and
symlink-based escapes, all confined to a real temporary directory tree
(``tmp_path``) so no host filesystem paths are ever actually touched.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from api.security.path_guard import PathTraversalError, resolve_within_base


@pytest.fixture
def base_dir(tmp_path: Path) -> Path:
    """A sandbox base directory containing one legitimate subdirectory."""
    base = tmp_path / "scrape_output"
    (base / "job_abc123").mkdir(parents=True)
    return base


class TestValidPathsAccepted:
    """Paths that stay within the base directory are accepted."""

    def test_relative_subdirectory_accepted(self, base_dir: Path) -> None:
        result = resolve_within_base("job_abc123", base_dir)
        assert result == (base_dir / "job_abc123").resolve()

    def test_base_dir_itself_accepted(self, base_dir: Path) -> None:
        result = resolve_within_base(".", base_dir)
        assert result == base_dir.resolve()

    def test_nonexistent_relative_subdir_still_resolves(
        self, base_dir: Path
    ) -> None:
        """The candidate need not exist yet — only containment is checked."""
        result = resolve_within_base("not-created-yet", base_dir)
        assert result == (base_dir / "not-created-yet").resolve()


class TestTraversalRejected:
    """Every requested escape vector is rejected."""

    def test_dotdot_traversal_rejected(self, base_dir: Path) -> None:
        with pytest.raises(PathTraversalError, match="outside the allowed base"):
            resolve_within_base("../../etc", base_dir)

    def test_absolute_escape_rejected(self, base_dir: Path) -> None:
        with pytest.raises(PathTraversalError, match="outside the allowed base"):
            resolve_within_base("/etc", base_dir)

    def test_absolute_escape_to_home_rejected(self, base_dir: Path) -> None:
        with pytest.raises(PathTraversalError):
            resolve_within_base("/etc/passwd", base_dir)

    def test_dotdot_prefix_inside_relative_rejected(self, base_dir: Path) -> None:
        with pytest.raises(PathTraversalError):
            resolve_within_base("job_abc123/../../../etc", base_dir)

    def test_symlink_escape_rejected(self, base_dir: Path, tmp_path: Path) -> None:
        """A symlink placed under the base but pointing outside it must not
        be treated as contained — resolve() follows the symlink to its real
        target before the containment check runs."""
        outside_target = tmp_path / "outside_secret"
        outside_target.mkdir()
        (outside_target / "secret.txt").write_text("do not read")

        escape_link = base_dir / "escape_link"
        escape_link.symlink_to(outside_target, target_is_directory=True)

        with pytest.raises(PathTraversalError, match="outside the allowed base"):
            resolve_within_base("escape_link", base_dir)


class TestBaseDirDoesNotNeedToExist:
    """The base directory itself may not exist yet (fresh dev environment)."""

    def test_missing_base_dir_still_validates_relative_path(
        self, tmp_path: Path
    ) -> None:
        missing_base = tmp_path / "does_not_exist_yet"
        result = resolve_within_base("job_x", missing_base)
        assert result == (missing_base / "job_x").resolve()

    def test_missing_base_dir_still_rejects_traversal(
        self, tmp_path: Path
    ) -> None:
        missing_base = tmp_path / "does_not_exist_yet"
        with pytest.raises(PathTraversalError):
            resolve_within_base("../../etc", missing_base)
