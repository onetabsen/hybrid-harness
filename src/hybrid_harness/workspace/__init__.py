"""Git snapshots, isolated proposal application, and local candidate composition."""

from ._operations import apply_changes, compose, head, read_snapshot
from ._paths import path_key, path_set, validate_path
from ._worktrees import cleanup_worktrees

__all__ = [
    "apply_changes",
    "cleanup_worktrees",
    "compose",
    "head",
    "path_key",
    "path_set",
    "read_snapshot",
    "validate_path",
]
