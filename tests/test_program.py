"""The program tool: a Python program that calls LocalForge tools in this server."""
import json

import pytest
from agent_runtime.config import Config
from test_runtime import make


def test_program_limits_and_concurrency_come_from_the_config(tmp_path):
    path = tmp_path / "lf.json"
    path.write_text(json.dumps({"workspace_root": str(tmp_path)}))
    cfg = Config.load(str(path))
    assert (cfg.program_timeout_seconds, cfg.program_max_timeout_seconds, cfg.program_max_calls) == (120, 280, 5000)
    # A running program holds one pool slot, so there are more of them.
    assert cfg.max_concurrency == 16
    path.write_text(json.dumps({"workspace_root": str(tmp_path), "program_timeout_seconds": 30,
                                "program_max_timeout_seconds": 60, "program_max_calls": 7}))
    cfg = Config.load(str(path))
    assert (cfg.program_timeout_seconds, cfg.program_max_timeout_seconds, cfg.program_max_calls) == (30, 60, 7)
    for key in ("program_timeout_seconds", "program_max_timeout_seconds", "program_max_calls"):
        path.write_text(json.dumps({"workspace_root": str(tmp_path), key: 0}))
        with pytest.raises(ValueError, match=f"{key} must be positive"):
            Config.load(str(path))
