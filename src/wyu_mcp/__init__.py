"""Wuyi University (五邑大学) academic management system MCP server."""

import os
from pathlib import Path

__version__ = "0.1.0"


def get_data_dir() -> Path:
    """Return the directory for runtime state (.env, .session.json, .cache.db)."""
    if env_dir := os.environ.get("WYU_DATA_DIR"):
        data_dir = Path(env_dir).expanduser()
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir
    project_root = Path(__file__).resolve().parents[2]
    if (project_root / "pyproject.toml").exists():
        return project_root
    data_dir = Path.home() / ".wyu-jwxt"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir
