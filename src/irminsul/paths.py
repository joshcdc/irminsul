"""Phase 5 (D1) — path hardening: realpath-under-root + remote/device rejection.

Decision 1 (docs/phase5-security-ux.md): explicitly-handed paths are trust
boundaries — `put --file`, `import <dir>`, `export --dir`, `init --dir`, and a
`recover` snapshot are the caller's gate (allowed anywhere, even outside the
vault). Confinement applies to DERIVED paths — slug→filename in `export`,
`import` recursion walking, and irminsul's own `~/.irminsul` internals — where
the program could be tricked into touching something it had no reason to.

Rule: resolve() first (follow every symlink/junction, collapse `.`/`..`,
normalize), THEN require the canonical path to be a descendant of the
canonical root. Fail closed: if safety can't be proven, refuse.
"""

from __future__ import annotations

import os
from pathlib import Path


class PathUnsafeError(ValueError):
    """A path could not be proven safe — fail closed (exit path: UsageError)."""


def is_remote_or_device(p) -> bool:
    """Reject UNC (``\\\\server\\share``) and device (``\\\\.\\``, ``\\\\?\\``) paths.

    Both share the two-leading-backslash form; the checks are lexical because
    these namespaces are not real local filesystem entries and must never be
    opened. Absolute local paths (``C:\\...``) and relative paths don't match.
    Correct on both Windows and POSIX (a leading-backslash relative path like
    ``\\foo`` is nonsense on either and safe to refuse).
    """
    s = os.path.normpath(str(p))
    return s.startswith("\\\\")


def ensure_under_root(p, root) -> Path:
    """Canonicalize `p`, then require it under the canonicalized `root`.

    Returns the resolved (canonical) path — callers use THAT path for every
    subsequent open/mkdir/write, never the raw string. Raises PathUnsafeError
    when the true final target escapes the root (``..`` climb, symlink/junction
    escape, planted marker file redirecting a write).
    """
    root_r = Path(root).resolve(strict=False)
    p_r = Path(p).resolve(strict=False)
    if not p_r.is_relative_to(root_r):
        raise PathUnsafeError(f"path escapes allowed root: {p}")
    return p_r
