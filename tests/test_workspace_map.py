"""workspace map: the repo map (agent_runtime/repomap.py) wired into the server."""
import json

import pytest
from agent_runtime.config import Config

REPO_MAP_KEYS = ("repo_map_time_budget_seconds", "repo_map_max_files", "repo_map_max_file_bytes")


def _load(tmp_path, **keys):
    path = tmp_path / "lf.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path), **keys}))
    return Config.load(str(path))


def test_repo_map_config_keys_have_defaults(tmp_path):
    cfg = _load(tmp_path)
    assert (cfg.repo_map_time_budget_seconds, cfg.repo_map_max_files, cfg.repo_map_max_file_bytes,
            cfg.repo_map_cache_files) == (20, 20000, 1_000_000, 50000)
    cfg = _load(tmp_path, repo_map_time_budget_seconds=5, repo_map_max_files=7, repo_map_max_file_bytes=9,
                repo_map_cache_files=0)
    assert (cfg.repo_map_time_budget_seconds, cfg.repo_map_max_files, cfg.repo_map_max_file_bytes,
            cfg.repo_map_cache_files) == (5, 7, 9, 0)


@pytest.mark.parametrize("key", REPO_MAP_KEYS)
def test_repo_map_limits_must_be_positive(tmp_path, key):
    for bad in (0, -1):
        with pytest.raises(ValueError, match=key + " must be positive"):
            _load(tmp_path, **{key: bad})


def test_repo_map_cache_files_is_zero_or_positive(tmp_path):
    with pytest.raises(ValueError, match="repo_map_cache_files must be 0"):
        _load(tmp_path, repo_map_cache_files=-1)
