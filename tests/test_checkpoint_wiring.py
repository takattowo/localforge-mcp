"""Checkpoints wired into the filesystem tool: backups before each edit, undo, restore, checkpoints."""
import hashlib
import json
from pathlib import Path

import pytest
from agent_runtime.checkpoints import CheckpointError
from agent_runtime.config import Config
from agent_runtime.errors import RuntimeFault
from test_runtime import make


def load(tmp_path, **keys):
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({"workspace_root": str(tmp_path), **keys}))
    return Config.load(str(cfg_file))


def beside(tmp_path, suffix):
    """A folder next to tmp_path, so listings of tmp_path don't see it."""
    return tmp_path.parent / (tmp_path.name + suffix)


def sha(data):
    return hashlib.sha256(data).hexdigest()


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


EDITS = {
    "write": {"action": "write", "content": "new\n"},
    "replace_text": {"action": "replace_text", "old_text": "two", "new_text": "2"},
    "multi_edit": {"action": "multi_edit", "edits": [{"old_text": "one", "new_text": "1"},
                                                     {"old_text": "two", "new_text": "2"}]},
}


@pytest.mark.parametrize("action", sorted(EDITS))
def test_each_edit_backs_the_file_up_first_and_settles_it(tmp_path, action):
    server = make(tmp_path)
    f = tmp_path / "a.txt"
    f.write_bytes(b"one\r\ntwo\r\n")
    done = server.call("filesystem", {"path": "a.txt", **EDITS[action]})
    store = server.cap.checkpoints
    entry = store.get(done["checkpoint"])
    assert (entry["action"], entry["existed"], Path(entry["path"])) == (action, True, f.resolve())
    assert entry["after_sha256"] == sha(f.read_bytes()) != entry["sha256"]
    store.restore(entry_id=entry["id"])
    assert f.read_bytes() == b"one\r\ntwo\r\n"


def test_a_write_that_creates_a_file_records_that_it_did_not_exist(tmp_path):
    server = make(tmp_path)
    done = server.call("filesystem", {"action": "write", "path": "new.txt", "content": "x"})
    assert server.cap.checkpoints.get(done["checkpoint"])["existed"] is False


def test_a_refused_edit_leaves_no_checkpoint(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_text("one")
    with pytest.raises(RuntimeFault):
        server.call("filesystem", {"action": "replace_text", "path": "a.txt", "old_text": "zzz", "new_text": "y"})
    assert server.cap.checkpoints.list() == []


def test_with_checkpoints_off_results_have_no_checkpoint_fields(tmp_path):
    server = make(tmp_path, checkpoints=False)
    done = server.call("filesystem", {"action": "write", "path": "a.txt", "content": "x"})
    assert not [k for k in done if k.startswith("checkpoint")]


def test_a_file_too_large_to_back_up_is_still_edited_with_a_note(tmp_path):
    server = make(tmp_path, checkpoint_max_bytes=10, checkpoint_max_file_bytes=5)
    (tmp_path / "a.txt").write_text("123456")
    done = server.call("filesystem", {"action": "write", "path": "a.txt", "content": "x"})
    assert done["checkpoint_skipped"] == "too_large" and "checkpoint" not in done
    assert "can't be undone" in done["note"] and (tmp_path / "a.txt").read_text() == "x"


def test_a_checkpoint_folder_another_server_holds_skips_the_backup_with_a_note(tmp_path):
    ck = str(beside(tmp_path, "-shared"))
    first = make(tmp_path, checkpoint_dir=ck)  # kept: a collected store would let go of the folder
    second = make(tmp_path, checkpoint_dir=ck)
    done = second.call("filesystem", {"action": "write", "path": "a.txt", "content": "x"})
    assert done["checkpoint_skipped"] == "in_use" and "another LocalForge" in done["note"]
    assert first.cap.checkpoints.list() == []


@pytest.mark.parametrize("error", [CheckpointError("not_found", "gone"), PermissionError(13, "denied")])
def test_a_settle_that_fails_does_not_fail_the_edit(tmp_path, monkeypatch, error):
    server = make(tmp_path)

    def failing(entry_id):
        raise error

    monkeypatch.setattr(server.cap.checkpoints, "settle", failing)
    done = server.call("filesystem", {"action": "write", "path": "a.txt", "content": "x"})
    assert done["checkpoint"] and (tmp_path / "a.txt").read_text() == "x"
