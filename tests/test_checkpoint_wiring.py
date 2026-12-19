"""Checkpoints wired into the filesystem tool: backups before each edit, undo, restore, checkpoints."""
import hashlib
import json
import os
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


def test_a_store_error_while_listing_is_its_runtime_fault(tmp_path, monkeypatch):
    server = make(tmp_path)

    def failing(**kwargs):
        raise CheckpointError("in_use", "this checkpoint store is closed")

    monkeypatch.setattr(server.cap.checkpoints, "list", failing)
    with pytest.raises(RuntimeFault) as caught:
        server.call("filesystem", {"action": "checkpoints"})
    assert (caught.value.code, caught.value.message) == ("in_use", "this checkpoint store is closed")


PATCH = """--- a/a.txt
+++ b/a.txt
@@ -1,1 +1,1 @@
-one
+uno
--- /dev/null
+++ b/new.txt
@@ -0,0 +1,1 @@
+fresh
"""


def test_a_patch_is_one_group_and_its_restore_puts_every_file_back(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"one\n")
    done = server.call("filesystem", {"action": "apply_patch", "path": ".", "patch": PATCH})
    store = server.cap.checkpoints
    ids = [f["checkpoint"] for f in done["files"]]
    assert {store.get(i)["group"] for i in ids} == {done["checkpoint_group"]}
    assert store.get(ids[0])["after_sha256"] == sha(b"uno\n")
    store.restore(group=done["checkpoint_group"])
    assert (tmp_path / "a.txt").read_bytes() == b"one\n" and not (tmp_path / "new.txt").exists()


def test_a_deleted_file_comes_back_with_undo(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"keep")
    done = server.call("filesystem", {"action": "delete", "path": "a.txt"})
    assert server.cap.checkpoints.get(done["checkpoint"])["action"] == "delete"
    server.cap.checkpoints.undo(tmp_path / "a.txt")
    assert (tmp_path / "a.txt").read_bytes() == b"keep"


def test_a_copy_backs_up_the_file_it_overwrites(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"new")
    (tmp_path / "b.txt").write_bytes(b"old")
    done = server.call("filesystem", {"action": "copy", "path": "a.txt", "destination": "b.txt", "overwrite": True})
    fresh = server.call("filesystem", {"action": "copy", "path": "a.txt", "destination": "c.txt"})
    store = server.cap.checkpoints
    assert store.get(done["checkpoint"])["action"] == "copy_destination"
    store.restore(entry_id=done["checkpoint"])
    store.restore(entry_id=fresh["checkpoint"])
    assert (tmp_path / "b.txt").read_bytes() == b"old" and not (tmp_path / "c.txt").exists()


@pytest.mark.parametrize("overwrite", [False, True])
def test_a_move_saves_both_ends_and_its_group_restore_puts_it_back(tmp_path, overwrite):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"a")
    if overwrite:
        (tmp_path / "b.txt").write_bytes(b"b")
    done = server.call("filesystem", {"action": "move", "path": "a.txt", "destination": "b.txt", "overwrite": overwrite})
    store = server.cap.checkpoints
    assert [store.get(done["checkpoint"][end])["action"] for end in ("source", "destination")] == [
        "move_source", "move_destination"]
    store.restore(group=done["checkpoint_group"])
    assert (tmp_path / "a.txt").read_bytes() == b"a"
    assert (tmp_path / "b.txt").read_bytes() == b"b" if overwrite else not (tmp_path / "b.txt").exists()


def test_a_move_across_drives_is_backed_up_and_settled_too(tmp_path, monkeypatch):
    from test_runtime import _other_drive
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"a")
    monkeypatch.setattr(Path, "replace", _other_drive)
    done = server.call("filesystem", {"action": "move", "path": "a.txt", "destination": "out/a.txt"})
    assert server.cap.checkpoints.get(done["checkpoint"]["destination"])["after_sha256"] == sha(b"a")


def fail_backup_of(monkeypatch, store, path):
    """Make the store's backup of path (only) fail, as a full disk or a held file would."""
    real, bad = store._stage_blob, str(Path(path).resolve())

    def stage(p):
        if str(Path(p).resolve()) == bad:
            raise OSError(28, "No space left on device")
        return real(p)

    monkeypatch.setattr(store, "_stage_blob", stage)


def test_a_patch_whose_backups_do_not_all_fit_still_gives_the_group_of_those_saved(tmp_path):
    server = make(tmp_path, checkpoint_max_bytes=12, checkpoint_max_file_bytes=12)
    patch = ""
    for name in "abcd":
        (tmp_path / f"{name}.txt").write_bytes(name.encode() * 3 + b"\n")
        patch += f"--- a/{name}.txt\n+++ b/{name}.txt\n@@ -1 +1 @@\n-{name * 3}\n+new\n"
    done = fs(server, action="apply_patch", path=".", patch=patch)
    assert [f.get("checkpoint_skipped") for f in done["files"]] == [None, None, None, "too_large_group"]
    assert "note" not in done["files"][3] and "why" not in done["files"][3]
    assert done["note"].startswith("1 file not backed up (d.txt: ") and "with filesystem undo" not in done["note"]
    group = done["checkpoint_group"]
    assert done["note"].endswith(f"The other 3 were saved: filesystem restore group={group} puts them back.")
    fs(server, action="restore", group=group)
    assert [(tmp_path / f"{name}.txt").read_bytes() for name in "abcd"] == [b"aaa\n", b"bbb\n", b"ccc\n", b"new\n"]


def test_a_move_whose_destination_backup_fails_gives_no_checkpoint_group(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"moved")
    (tmp_path / "b.txt").write_bytes(b"old")
    fail_backup_of(monkeypatch, server.cap.checkpoints, tmp_path / "b.txt")
    done = fs(server, action="move", path="a.txt", destination="b.txt", overwrite=True)
    assert done["checkpoint_skipped"] == "error" and "checkpoint_group" not in done


def test_a_move_whose_source_has_no_backup_offers_no_undo_that_deletes_it(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"only copy")
    fail_backup_of(monkeypatch, server.cap.checkpoints, tmp_path / "a.txt")
    done = server.call("filesystem", {"action": "move", "path": "a.txt", "destination": "b.txt"})
    assert done["checkpoint_skipped"] == "error" and "checkpoint_group" not in done and "checkpoint" not in done
    assert "can't be undone" in done["note"]
    with pytest.raises(RuntimeFault):
        server.call("filesystem", {"action": "undo", "path": "b.txt"})
    assert (tmp_path / "b.txt").read_bytes() == b"only copy" and server.cap.checkpoints.list() == []


def test_an_overwrite_move_whose_source_backup_fails_still_saves_what_it_replaced(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"moved")
    (tmp_path / "b.txt").write_bytes(b"old")
    fail_backup_of(monkeypatch, server.cap.checkpoints, tmp_path / "a.txt")
    done = fs(server, action="move", path="a.txt", destination="b.txt", overwrite=True)
    assert done["checkpoint_skipped"] == "error" and "checkpoint_group" not in done and "checkpoint" not in done
    assert done["note"].startswith("No backup of the moved file (the backup failed (")
    assert "b.txt puts it back and keeps the moved file in the undo_group." in done["note"]
    assert "can't be undone with filesystem undo" not in done["note"] and "move it aside" not in done["note"]
    back = fs(server, action="undo", path="b.txt")
    assert (tmp_path / "b.txt").read_bytes() == b"old"
    fs(server, action="restore", group=back["undo_group"])  # the moved content was saved before the undo
    assert (tmp_path / "b.txt").read_bytes() == b"moved"


def test_an_overwrite_move_of_a_source_too_large_to_back_up_still_saves_what_it_replaced(tmp_path):
    server = make(tmp_path, checkpoint_max_bytes=10, checkpoint_max_file_bytes=5)
    (tmp_path / "a.txt").write_bytes(b"123456")
    (tmp_path / "b.txt").write_bytes(b"old")
    done = fs(server, action="move", path="a.txt", destination="b.txt", overwrite=True)
    assert done["checkpoint_skipped"] == "too_large" and "checkpoint_group" not in done
    assert done["note"].startswith("No backup of the moved file (the file is over checkpoint_max_file_bytes), "
                                   "so the move can't be undone as a whole.")
    assert done["note"].endswith("undo_group. The moved file is over checkpoint_max_file_bytes, so move it "
                                 "aside first; undo refuses while it sits there.")
    assert "can't be undone with filesystem undo" not in done["note"]
    with pytest.raises(RuntimeFault, match=r"b\.txt is too large to back up"):
        fs(server, action="undo", path="b.txt")  # it can't save the moved file first, so it leaves it
    assert (tmp_path / "b.txt").read_bytes() == b"123456"
    (tmp_path / "b.txt").rename(tmp_path / "kept.txt")
    fs(server, action="undo", path="b.txt")
    assert (tmp_path / "b.txt").read_bytes() == b"old" and (tmp_path / "kept.txt").read_bytes() == b"123456"


def test_a_folder_move_with_a_file_not_backed_up_never_deletes_that_file(tmp_path, monkeypatch):
    server = make(tmp_path)
    tree(tmp_path / "d")
    fail_backup_of(monkeypatch, server.cap.checkpoints, tmp_path / "d" / "a.txt")
    done = server.call("filesystem", {"action": "move", "path": "d", "destination": "m"})
    assert done["checkpoint_skipped"] == "error" and "checkpoint_group" not in done
    assert done["checkpoint_files"] == 1 and "1 file not backed up (a.txt)" in done["note"]
    assert "an undo of the rest leaves it behind" in done["note"]
    with pytest.raises(RuntimeFault):
        server.call("filesystem", {"action": "undo", "path": "m/a.txt"})
    server.call("filesystem", {"action": "undo", "path": "m/sub/b.txt"})  # the file that was backed up goes back
    assert (tmp_path / "m" / "a.txt").read_bytes() == b"a" and (tmp_path / "d" / "sub" / "b.txt").read_bytes() == b"bb"
    assert str((tmp_path / "m" / "a.txt").resolve()) not in {e["path"] for e in server.cap.checkpoints.list()}


def test_a_folder_move_names_at_most_five_files_it_could_not_back_up(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "d").mkdir()
    for name in ("f1", "f2", "f3", "f4", "f5", "f6", "f7", "ok"):
        (tmp_path / "d" / name).write_bytes(name.encode())
    store, real = server.cap.checkpoints, server.cap.checkpoints._stage_blob

    def stage(p):
        if Path(p).name.startswith("f"):
            raise OSError(28, "No space left on device")
        return real(p)

    monkeypatch.setattr(store, "_stage_blob", stage)
    done = fs(server, action="move", path="d", destination="m")
    assert done["checkpoint_files"] == 1 and "7 files not backed up (f1, f2, f3, f4, f5 +2 more)" in done["note"]
    assert "an undo of the rest leaves them behind" in done["note"]


def tree(root):
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_bytes(b"a")
    (root / "sub" / "b.txt").write_bytes(b"bb")


def files_under(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_a_folder_delete_backs_up_each_file_and_a_group_restore_brings_them_back(tmp_path):
    server = make(tmp_path)
    tree(tmp_path / "d")
    done = server.call("filesystem", {"action": "delete", "path": "d", "recursive": True})
    assert done["checkpoint_files"] == 2 and "checkpoint_skipped" not in done
    server.cap.checkpoints.restore(group=done["checkpoint_group"])
    assert files_under(tmp_path / "d") == ["a.txt", "sub/b.txt"] and (tmp_path / "d" / "sub" / "b.txt").read_bytes() == b"bb"


def test_a_folder_delete_with_a_file_not_backed_up_still_restores_the_rest_by_group(tmp_path, monkeypatch):
    server = make(tmp_path)
    tree(tmp_path / "d")
    (tmp_path / "d" / "c.txt").write_bytes(b"c")
    fail_backup_of(monkeypatch, server.cap.checkpoints, tmp_path / "d" / "a.txt")
    done = fs(server, action="delete", path="d", recursive=True)
    assert done["checkpoint_skipped"] == "error" and done["checkpoint_files"] == 2
    assert done["note"].startswith("1 file not backed up (a.txt: the backup failed (")
    assert "with filesystem undo" not in done["note"] and "leaves it behind" not in done["note"]
    group = done["checkpoint_group"]
    assert done["note"].endswith(f"The other 2 were saved: filesystem restore group={group} puts them back.")
    fs(server, action="restore", group=group)
    assert files_under(tmp_path / "d") == ["c.txt", "sub/b.txt"]


def test_a_folder_move_and_copy_are_put_back_by_their_group(tmp_path):
    server = make(tmp_path)
    tree(tmp_path / "d")
    copied = server.call("filesystem", {"action": "copy", "path": "d", "destination": "c", "recursive": True})
    moved = server.call("filesystem", {"action": "move", "path": "d", "destination": "m"})
    assert copied["checkpoint_files"] == moved["checkpoint_files"] == 2
    store = server.cap.checkpoints
    store.restore(group=moved["checkpoint_group"])
    store.restore(group=copied["checkpoint_group"])
    assert files_under(tmp_path / "d") == ["a.txt", "sub/b.txt"]
    assert files_under(tmp_path / "m") == files_under(tmp_path / "c") == []


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_a_folder_backup_does_not_follow_a_junction_out_of_it(tmp_path):
    from test_workspace_map import _junction
    root, outside = tmp_path / "root", tmp_path / "outside"
    tree(root / "d")
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"s")
    _junction(root / "d" / "j", outside)
    server = make(root)
    done = server.call("filesystem", {"action": "move", "path": "d", "destination": "m"})
    assert done["checkpoint_files"] == 2
    assert sorted(Path(e["path"]).name for e in server.cap.checkpoints.list()) == ["a.txt", "a.txt", "b.txt", "b.txt"]
    assert "1 link not backed up; undo won't recreate it" in done["note"]


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_a_folder_delete_with_a_junction_in_it_says_undo_will_not_recreate_the_link(tmp_path):
    from test_workspace_map import _junction
    root, outside = tmp_path / "root", tmp_path / "outside"
    tree(root / "d")
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"s")
    _junction(root / "d" / "j", outside)
    server = make(root)
    done = fs(server, action="delete", path="d", recursive=True)
    assert done["checkpoint_files"] == 2 and "1 link not backed up; undo won't recreate it" in done["note"]
    assert (outside / "secret.txt").read_bytes() == b"s"
    fs(server, action="restore", group=done["checkpoint_group"])
    assert files_under(root / "d") == ["a.txt", "sub/b.txt"] and not os.path.lexists(root / "d" / "j")


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_a_folder_copy_with_a_junction_in_it_says_undo_will_not_recreate_the_link(tmp_path):
    from test_workspace_map import _junction
    root, outside = tmp_path / "root", tmp_path / "outside"
    tree(root / "d")
    outside.mkdir()
    _junction(root / "d" / "j", outside)
    server = make(root)
    done = fs(server, action="copy", path="d", destination="c", recursive=True)
    assert done["checkpoint_files"] == 2 and "1 link not backed up; undo won't recreate it" in done["note"]


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_a_folder_that_is_itself_a_link_is_not_backed_up(tmp_path):
    from test_workspace_map import _junction
    tree(tmp_path / "real")
    _junction(tmp_path / "j", tmp_path / "real")
    server, out = make(tmp_path), {}
    assert server.cap._checkpoint_folder(out, tmp_path / "j", "delete", lambda f: [(f, "delete")]) == []
    assert out["checkpoint_skipped"] == "link" and "can't be undone" in out["note"]
    assert server.cap.checkpoints.list() == []


def test_a_folder_past_the_file_cap_is_deleted_without_a_checkpoint(tmp_path, monkeypatch):
    from agent_runtime import capabilities
    assert capabilities.FOLDER_CHECKPOINT_FILES == 500
    monkeypatch.setattr(capabilities, "FOLDER_CHECKPOINT_FILES", 1)
    server = make(tmp_path)
    tree(tmp_path / "d")
    done = server.call("filesystem", {"action": "delete", "path": "d", "recursive": True})
    assert done["checkpoint_skipped"] == "too_many_files" and "checkpoint_group" not in done
    assert not (tmp_path / "d").exists() and server.cap.checkpoints.list() == []


def test_a_folder_over_half_of_checkpoint_max_bytes_is_not_backed_up(tmp_path):
    server = make(tmp_path, checkpoint_max_bytes=4, checkpoint_max_file_bytes=4)
    tree(tmp_path / "d")
    (tmp_path / "d" / "c.txt").write_bytes(b"c")
    done = server.call("filesystem", {"action": "delete", "path": "d", "recursive": True})
    assert done["checkpoint_skipped"] == "too_large_group" and server.cap.checkpoints.list() == []


def test_a_delete_refused_for_a_folder_that_is_not_empty_stores_nothing(tmp_path):
    server = make(tmp_path)
    tree(tmp_path / "d")
    with pytest.raises(RuntimeFault):
        server.call("filesystem", {"action": "delete", "path": "d"})
    assert files_under(tmp_path / "d") == ["a.txt", "sub/b.txt"] and server.cap.checkpoints.list() == []


# The partial-note wording, exactly as the code gives it now, so a later change is caught.
DISK_FULL = "the backup failed (OSError: [Errno 28] No space left on device)"


def test_partial_note_of_a_folder_delete_with_one_file_not_backed_up(tmp_path, monkeypatch):
    server = make(tmp_path)
    tree(tmp_path / "d")
    (tmp_path / "d" / "c.txt").write_bytes(b"c")
    fail_backup_of(monkeypatch, server.cap.checkpoints, tmp_path / "d" / "a.txt")
    done = fs(server, action="delete", path="d", recursive=True)
    assert done["note"] == (f"1 file not backed up (a.txt: {DISK_FULL}); it can't be undone. The other 2 were "
                            f"saved: filesystem restore group={done['checkpoint_group']} puts them back.")


def test_partial_note_of_a_patch_with_one_file_skipped(tmp_path):
    server = make(tmp_path, checkpoint_max_file_bytes=5)
    (tmp_path / "a.txt").write_bytes(b"old\n")
    (tmp_path / "b.txt").write_bytes(b"longer\n")
    patch = ("--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new\n"
             "--- a/b.txt\n+++ b/b.txt\n@@ -1 +1 @@\n-longer\n+new\n")
    done = fs(server, action="apply_patch", path=".", patch=patch)
    assert "note" not in done["files"][1]
    assert done["note"] == ("1 file not backed up (b.txt: the file is over checkpoint_max_file_bytes); it can't be "
                            f"undone. The other 1 was saved: filesystem restore group={done['checkpoint_group']} "
                            "puts it back.")


def test_no_partial_note_when_every_backup_was_skipped(tmp_path):
    server = make(tmp_path, checkpoint_max_file_bytes=1)
    for name in "ab":
        (tmp_path / f"{name}.txt").write_bytes(b"old\n")
    patch = "".join(f"--- a/{n}.txt\n+++ b/{n}.txt\n@@ -1 +1 @@\n-old\n+new\n" for n in "ab")
    done = fs(server, action="apply_patch", path=".", patch=patch)
    assert "note" not in done and "checkpoint_group" not in done
    assert [f["note"] for f in done["files"]] == ["No checkpoint: the file is over checkpoint_max_file_bytes; "
                                                  "this edit can't be undone with filesystem undo."] * 2


def test_partial_note_of_a_folder_move_whose_source_file_could_not_be_backed_up(tmp_path, monkeypatch):
    server = make(tmp_path)
    tree(tmp_path / "d")
    fail_backup_of(monkeypatch, server.cap.checkpoints, tmp_path / "d" / "a.txt")
    done = fs(server, action="move", path="d", destination="m")
    # No group (a folder move's source rule), so the skip note of the first file comes first.
    assert done["note"] == (f"No checkpoint: {DISK_FULL}; this edit can't be undone with filesystem undo. "
                            "1 file not backed up (a.txt); an undo of the rest leaves it behind.")


def fs(server, **arguments):
    return server.call("filesystem", arguments)


def test_undo_steps_back_through_writes_and_restore_of_its_undo_group_redoes(tmp_path):
    server = make(tmp_path)
    f = tmp_path / "a.txt"
    f.write_bytes(b"v0")
    first = fs(server, action="write", path="a.txt", content="v1")
    fs(server, action="write", path="a.txt", content="v2")
    back = fs(server, action="undo", path="a.txt")
    assert f.read_bytes() == b"v1" and back["restored"][0]["result"] == "written" and back["undo_group"]
    assert fs(server, action="undo", path="a.txt")["undone"] == first["checkpoint"] and f.read_bytes() == b"v0"
    redo = fs(server, action="restore", group=back["undo_group"])
    assert f.read_bytes() == b"v2" and redo["undo_group"]


def test_restore_by_group_puts_a_patch_back_and_undo_puts_a_delete_back(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"one\n")
    patched = fs(server, action="apply_patch", path=".", patch=PATCH)
    fs(server, action="restore", group=patched["checkpoint_group"])
    assert (tmp_path / "a.txt").read_bytes() == b"one\n" and not (tmp_path / "new.txt").exists()
    fs(server, action="delete", path="a.txt")
    fs(server, action="undo", path="a.txt")
    assert (tmp_path / "a.txt").read_bytes() == b"one\n"


@pytest.mark.parametrize("end", ["a.txt", "b.txt"])
def test_undo_of_either_end_of_a_move_puts_it_back_with_both_ends_locked(tmp_path, monkeypatch, end):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"a")
    fs(server, action="move", path="a.txt", destination="b.txt")
    store, real, held = server.cap.checkpoints, server.cap.checkpoints.undo, []

    def watched(path):
        held.append([server.cap._path_lock(tmp_path.resolve() / n).locked() for n in ("a.txt", "b.txt")])
        return real(path)

    monkeypatch.setattr(store, "undo", watched)
    fs(server, action="undo", path=end)
    assert held == [[True, True]]
    assert (tmp_path / "a.txt").read_bytes() == b"a" and not (tmp_path / "b.txt").exists()


def test_undo_locks_again_when_the_files_it_needs_change_while_it_waits(tmp_path):
    server = make(tmp_path)
    a, b = (tmp_path / "a.txt").resolve(), (tmp_path / "b.txt").resolve()
    answers, held = [[str(a)], [str(a), str(b)]], []  # a move of a.txt finished while undo waited

    def find():
        return answers.pop(0) if len(answers) > 1 else answers[0]

    def run():
        held.append([server.cap._path_lock(p).locked() for p in (a, b)])
        return "done"

    assert server.cap._run_locked(find, run) == "done" and held == [[True, True]] and answers == [[str(a), str(b)]]
    names = iter(range(10))
    with pytest.raises(RuntimeFault) as caught:
        server.cap._run_locked(lambda: [str(tmp_path / f"f{next(names)}")], run)
    assert caught.value.code == "in_use" and len(held) == 1


def test_restore_holds_the_lock_of_every_file_it_writes(tmp_path, monkeypatch):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"one\n")
    patched = fs(server, action="apply_patch", path=".", patch=PATCH)
    store, real, held = server.cap.checkpoints, server.cap.checkpoints.restore, []

    def watched(**kwargs):
        held.append([server.cap._path_lock(tmp_path.resolve() / n).locked() for n in ("a.txt", "new.txt")])
        return real(**kwargs)

    monkeypatch.setattr(store, "restore", watched)
    fs(server, action="restore", group=patched["checkpoint_group"])
    fs(server, action="restore", checkpoint=patched["files"][0]["checkpoint"])
    assert held[0] == [True, True] and held[1][0]  # new.txt may share a.txt's lock stripe: not checked


def test_checkpoints_lists_by_file_folder_and_group(tmp_path):
    server = make(tmp_path)
    tree(tmp_path / "d")
    one = fs(server, action="write", path="d/a.txt", content="x")
    two = fs(server, action="write", path="d/sub/b.txt", content="y")
    fs(server, action="write", path="top.txt", content="z")
    listed = fs(server, action="checkpoints")
    assert len(listed["checkpoints"]) == listed["entries"] == 3 and listed["bytes"] == 3 and listed["root"]
    assert [e["id"] for e in fs(server, action="checkpoints", path="d")["checkpoints"]] == [two["checkpoint"], one["checkpoint"]]
    assert [e["id"] for e in fs(server, action="checkpoints", path="d/a.txt")["checkpoints"]] == [one["checkpoint"]]
    group = server.cap.checkpoints.get(two["checkpoint"])["group"]
    assert [e["id"] for e in fs(server, action="checkpoints", group=group)["checkpoints"]] == [two["checkpoint"]]
    assert len(fs(server, action="checkpoints", limit=1)["checkpoints"]) == 1
    fs(server, action="delete", path="d", recursive=True)
    assert len(fs(server, action="checkpoints", path="d")["checkpoints"]) == 4  # a deleted folder still lists


def test_restore_needs_one_of_checkpoint_or_group_and_says_when_checkpoints_is_off(tmp_path):
    server = make(tmp_path)
    for arguments in ({}, {"checkpoint": "x", "group": "y"}):
        with pytest.raises(RuntimeFault) as caught:
            fs(server, action="restore", **arguments)
        assert caught.value.code == "invalid_arguments"
    with pytest.raises(RuntimeFault) as caught:
        fs(server, action="undo", path="never.txt")
    assert caught.value.code == "not_found"
    off = make(tmp_path, checkpoints=False)
    assert fs(off, action="checkpoints") == {"checkpoints": [], "note": "checkpoints is off in the config"}
    with pytest.raises(RuntimeFault, match="checkpoints is off"):
        fs(off, action="undo", path="a.txt")


def test_read_only_mode_lists_checkpoints_but_cannot_restore(tmp_path):
    ck = str(beside(tmp_path, "-shared"))
    dev = make(tmp_path, checkpoint_dir=ck)
    done = fs(dev, action="write", path="a.txt", content="x")
    dev.cleanup()
    readonly = make(tmp_path, "READ_ONLY", checkpoint_dir=ck, require_absolute_paths=True)
    assert [e["id"] for e in fs(readonly, action="checkpoints")["checkpoints"]] == [done["checkpoint"]]
    for arguments in ({"action": "restore", "checkpoint": done["checkpoint"]}, {"action": "undo", "path": str(tmp_path / "a.txt")}):
        with pytest.raises(RuntimeFault) as caught:
            fs(readonly, **arguments)
        assert caught.value.code == "permission_denied"
    assert (tmp_path / "a.txt").read_text() == "x"


def test_checkpoints_lists_only_files_under_the_read_roots(tmp_path):
    ck = str(beside(tmp_path, "-shared"))
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    dev = make(tmp_path / "one", checkpoint_dir=ck)
    other = fs(dev, action="write", path="a.txt", content="x")
    dev.cleanup()
    dev = make(tmp_path / "two", checkpoint_dir=ck)
    mine = fs(dev, action="write", path="b.txt", content="y")
    dev.cleanup()
    readonly = make(tmp_path / "two", "READ_ONLY", checkpoint_dir=ck)
    assert [e["id"] for e in fs(readonly, action="checkpoints")["checkpoints"]] == [mine["checkpoint"]]
    group = readonly.cap.checkpoints.get(other["checkpoint"])["group"]
    assert fs(readonly, action="checkpoints", group=group)["checkpoints"] == []
    assert len(fs(readonly, action="checkpoints", limit=1)["checkpoints"]) == 1  # the limit counts only what it shows


def test_a_restore_outside_the_write_roots_is_refused(tmp_path):
    ck = str(beside(tmp_path, "-shared"))
    dev = make(tmp_path, checkpoint_dir=ck)
    (tmp_path / "sub").mkdir()
    done = fs(dev, action="write", path="a.txt", content="x")
    dev.cleanup()
    from agent_runtime.server import Server
    narrow = Server(Config(str(tmp_path), allowed_read_roots=[str(tmp_path)], allowed_write_roots=[str(tmp_path / "sub")],
                           checkpoint_dir=ck, require_absolute_paths=False))
    for arguments in ({"action": "restore", "checkpoint": done["checkpoint"]}, {"action": "undo", "path": "a.txt"}):
        with pytest.raises(RuntimeFault):
            fs(narrow, **arguments)
    assert (tmp_path / "a.txt").read_text() == "x"


def test_with_absolute_paths_required_checkpoints_and_restore_need_no_path_but_undo_does(tmp_path):
    server = make(tmp_path, require_absolute_paths=True)
    done = fs(server, action="write", path=str(tmp_path / "a.txt"), content="x")
    assert fs(server, action="checkpoints")["checkpoints"]
    with pytest.raises(RuntimeFault) as caught:
        fs(server, action="undo", path="a.txt")
    assert caught.value.code == "relative_path"
    with pytest.raises(RuntimeFault, match="undo requires path") as caught:
        fs(server, action="undo")
    assert caught.value.code == "invalid_arguments"
    fs(server, action="restore", checkpoint=done["checkpoint"])
    assert not (tmp_path / "a.txt").exists()


def test_a_restore_that_fails_midway_names_what_it_did_in_the_fault_data(tmp_path, monkeypatch):
    server = make(tmp_path)
    done = fs(server, action="write", path="a.txt", content="x")
    error = CheckpointError("restore_failed", "boom")
    error.restored, error.undo_group = [str(tmp_path / "a.txt")], "g1"

    def failing(**kwargs):
        (tmp_path / "a.txt").write_text("put back, then it failed")
        raise error

    monkeypatch.setattr(server.cap.checkpoints, "restore", failing)
    with pytest.raises(RuntimeFault) as caught:
        fs(server, action="restore", checkpoint=done["checkpoint"])
    assert (caught.value.code, caught.value.data) == ("restore_failed", {"restored": [str(tmp_path / "a.txt")], "undo_group": "g1"})
    assert "changed_since_read" not in fs(server, action="write", path="a.txt", content="y")  # what it put back is known


def test_undo_restore_and_checkpoints_work_through_batch_and_program(tmp_path):
    server = make(tmp_path)
    (tmp_path / "a.txt").write_bytes(b"v0")
    out = server.call("batch", {"sequential": True, "calls": [
        {"tool": "filesystem", "arguments": {"action": "write", "path": "a.txt", "content": "v1"}},
        {"tool": "filesystem", "arguments": {"action": "undo", "path": "a.txt"}},
        {"tool": "filesystem", "arguments": {"action": "checkpoints", "path": "a.txt"}}]})
    assert out["completed"] == 3 and (tmp_path / "a.txt").read_bytes() == b"v0"
    assert len(out["results"][2]["result"]["checkpoints"]) == 2  # the write and the undo's own backup
    ran = server.call("program", {"code": (
        "lf.filesystem(action='write', path='a.txt', content='v2')\n"
        "g = lf.filesystem(action='move', path='a.txt', destination='b.txt')['checkpoint_group']\n"
        "back = lf.filesystem(action='restore', group=g)\n"
        "return [r['result'] for r in back['restored']]")})
    assert ran["ok"] and sorted(ran["value"]) == ["deleted", "written"], ran
    assert (tmp_path / "a.txt").read_bytes() == b"v2" and not (tmp_path / "b.txt").exists()
