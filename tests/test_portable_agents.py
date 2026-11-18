"""Worker file access follows each user's home without widening the scopes."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_worker_scopes_resolve_for_another_user(tmp_path, monkeypatch):
    home = tmp_path / "support colleague"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for filename in ("vse-answerer.json", "vse-vision.json"):
        agent = json.loads((ROOT / "agents" / filename).read_text())
        scopes = agent["toolsSettings"]["fs_read"]["allowedPaths"]
        assert scopes
        for scope in scopes:
            expanded = Path(scope).expanduser()
            assert expanded.is_relative_to(home / "repos")
        assert "~/.ssh/**" in agent["toolsSettings"]["fs_read"]["deniedPaths"]
