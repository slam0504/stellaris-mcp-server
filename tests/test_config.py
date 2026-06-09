from __future__ import annotations

from pathlib import Path

from stellaris_mcp.config import default_db_path


def test_default_db_path_is_repo_data_dir() -> None:
    p = default_db_path()
    assert p.name == "stellaris.db"
    assert p.parent.name == "data"
    assert p.is_absolute()


def test_env_override(monkeypatch, tmp_path: Path) -> None:
    target = tmp_path / "custom.db"
    monkeypatch.setenv("STELLARIS_MCP_DB", str(target))
    assert default_db_path() == target.resolve()
