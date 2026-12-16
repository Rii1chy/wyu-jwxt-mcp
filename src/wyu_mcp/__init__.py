"""Wuyi University (五邑大学) academic management system MCP server."""

from __future__ import annotations

import os
from pathlib import Path

__version__ = "0.2.0"


def ensure_private_dir(path: Path) -> Path:
    """Create directory if needed and tighten permissions to 0700 on POSIX."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def ensure_private_file(path: Path) -> None:
    """Tighten file permissions to 0600 on POSIX."""
    if os.name == "posix" and path.exists():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def write_private_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Write text to a file with 0600 permissions on POSIX."""
    ensure_private_dir(path.parent)
    if os.name == "posix":
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding=encoding) as fh:
                fh.write(content)
        finally:
            ensure_private_file(path)
    else:
        path.write_text(content, encoding=encoding)


def get_data_dir() -> Path:
    """Return the dedicated directory for runtime state (.env, .session.json, .cache.db).

    Defaults to ``~/.wyu-jwxt`` and can be overridden via ``WYU_DATA_DIR``.
    """
    if env_dir := os.environ.get("WYU_DATA_DIR"):
        data_dir = Path(env_dir).expanduser()
    else:
        data_dir = Path.home() / ".wyu-jwxt"
    return ensure_private_dir(data_dir)
