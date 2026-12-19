"""Checkpoints wired into the filesystem tool: backups before each edit, undo, restore, checkpoints."""
import json
from pathlib import Path

import pytest
from agent_runtime.config import Config
from test_runtime import make


def load(tmp_path, **keys):
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({"workspace_root": str(tmp_path), **keys}))
    return Config.load(str(cfg_file))


def beside(tmp_path, suffix):
    """A folder next to tmp_path, so listings of tmp_path don't see it."""
    return tmp_path.parent / (tmp_path.name + suffix)


@pytest.mark.parametrize("keys, message", [
    ({"checkpoints": "yes"}, "checkpoints must be true or false"),
    ({"checkpoint_dir": " "}, "checkpoint_dir must be a folder path"),
    ({"checkpoint_days": 0}, "checkpoint_days must be positive"),
    ({"checkpoint_max_bytes": True}, "checkpoint_max_bytes must be positive"),
    ({"checkpoint_max_file_bytes": -1}, "checkpoint_max_file_bytes must be positive"),
    ({"checkpoint_max_bytes": 10, "checkpoint_max_file_bytes": 20},
     "checkpoint_max_bytes must be at least checkpoint_max_file_bytes"),
])
def test_config_refuses_bad_checkpoint_keys(tmp_path, keys, message):
    with pytest.raises(ValueError, match=message):
        load(tmp_path, **keys)


def test_config_checkpoint_defaults_and_expanded_dir(tmp_path):
    cfg = load(tmp_path, checkpoint_dir="~/ck")
    assert cfg.checkpoint_dir == str(Path("~/ck").expanduser())
    assert (cfg.checkpoints, cfg.checkpoint_days, cfg.checkpoint_max_bytes, cfg.checkpoint_max_file_bytes) == (
        True, 7, 1_000_000_000, 20_000_000)


def test_the_server_keeps_backups_in_checkpoint_dir_or_none_when_off(tmp_path):
    own = beside(tmp_path, "-own")
    assert make(tmp_path, checkpoint_dir=str(own)).cap.checkpoints.root == own
    assert make(tmp_path, checkpoints=False).cap.checkpoints is None


def test_an_unusable_checkpoint_dir_turns_checkpoints_off_not_the_server(tmp_path, capsys):
    blocker = beside(tmp_path, "-file")
    blocker.write_text("x")
    server = make(tmp_path, checkpoint_dir=str(blocker / "ck"))
    assert server.cap.checkpoints is None and "checkpoints off" in capsys.readouterr().err


def test_cleanup_releases_the_checkpoint_folder(tmp_path):
    ck = str(beside(tmp_path, "-shared"))
    first, second = make(tmp_path, checkpoint_dir=ck), make(tmp_path, checkpoint_dir=ck)
    with pytest.raises(Exception, match="another LocalForge"):
        second.cap.checkpoints.list()
    first.cleanup()
    assert second.cap.checkpoints.list() == []
