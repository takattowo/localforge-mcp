"""File checkpoints: backups taken before LocalForge changes a file, undo and restore."""
import hashlib
import os
import shutil

import pytest
from agent_runtime.checkpoints import CheckpointError, CheckpointStore


def sha(data):
    return hashlib.sha256(data).hexdigest()


def blob_files(store):
    return sorted(p.name for p in (store.root / "blobs").glob("*/*"))


@pytest.fixture
def store(tmp_path):
    return CheckpointStore(tmp_path / "ck")


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    return folder


def test_restore_puts_back_the_exact_bytes_an_edit_replaced(store, work):
    f = work / "a.txt"
    f.write_bytes(b"one\r\ntwo\n")
    entry = store.save(f, group=store.begin("write a"), action="write")
    assert (entry["existed"], entry["size"], entry["sha256"]) == (True, 9, sha(b"one\r\ntwo\n"))
    assert entry["path"] == str(f) and entry["action"] == "write"
    f.write_bytes(b"changed")
    result = store.restore(entry_id=entry["id"])
    assert f.read_bytes() == b"one\r\ntwo\n"
    assert result["restored"] == [{"path": str(f), "entry_id": entry["id"], "result": "written"}]
    assert result["undo_group"]


def test_restoring_a_file_localforge_created_deletes_it(store, work):
    f = work / "new.txt"
    entry = store.save(f, group=store.begin(), action="write")
    assert entry["existed"] is False and entry["sha256"] is None
    f.write_text("made")
    assert store.restore(entry_id=entry["id"])["restored"][0]["result"] == "deleted"
    assert not f.exists()


def test_restoring_a_file_localforge_deleted_recreates_it_and_its_folder(store, work):
    f = work / "sub" / "deep" / "gone.txt"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"keep me")
    entry = store.save(f, group=store.begin(), action="delete")
    shutil.rmtree(work / "sub")
    assert store.restore(entry_id=entry["id"])["restored"][0]["result"] == "written"
    assert f.read_bytes() == b"keep me"


def test_restoring_an_unchanged_file_leaves_it(store, work):
    f = work / "a.txt"
    f.write_bytes(b"same")
    entry = store.save(f, group=store.begin(), action="write")
    assert store.restore(entry_id=entry["id"])["restored"][0]["result"] == "unchanged"


def test_identical_content_is_stored_once(store, work):
    (work / "a.txt").write_bytes(b"twin")
    (work / "b.txt").write_bytes(b"twin")
    group = store.begin()
    store.save(work / "a.txt", group=group, action="write")
    store.save(work / "b.txt", group=group, action="write")
    assert blob_files(store) == [sha(b"twin")]
    assert store.stats()["blobs"] == 1


def test_too_large_files_and_directories_are_skipped(tmp_path, work):
    store = CheckpointStore(tmp_path / "ck", max_file_bytes=10)
    (work / "big.bin").write_bytes(b"x" * 11)
    (work / "ok.bin").write_bytes(b"x" * 10)
    group = store.begin()
    assert store.save(work / "big.bin", group=group, action="write") == {"skipped": "too_large", "size": 11}
    assert store.save(work, group=group, action="delete") == {"skipped": "directory"}
    assert store.save(work / "ok.bin", group=group, action="write")["size"] == 10
    assert [e["path"] for e in store.list()] == [str(work / "ok.bin")]


def test_a_failing_save_reports_instead_of_raising(store, work):
    f = work / "a.txt"
    f.write_text("x")
    shutil.rmtree(store.root / "blobs")
    (store.root / "blobs").write_text("in the way")
    skipped = store.save(f, group=store.begin(), action="write")
    assert skipped["skipped"] == "error" and skipped["error"] and "\n" not in skipped["error"]
    assert store.list() == []


def test_list_filters_by_path_folder_and_group_newest_first(store, work):
    (work / "sub").mkdir()
    for name in ("a.txt", "sub/b.txt", "sub/c.txt"):
        (work / name).write_text(name)
    first, second = store.begin(), store.begin()
    a = store.save(work / "a.txt", group=first, action="write")
    b = store.save(work / "sub" / "b.txt", group=second, action="apply_patch")
    c = store.save(work / "sub" / "c.txt", group=second, action="apply_patch")
    ids = lambda entries: [e["id"] for e in entries]
    assert ids(store.list()) == [c["id"], b["id"], a["id"]]
    assert ids(store.list(path=work / "a.txt")) == [a["id"]]
    assert ids(store.list(folder=work / "sub")) == [c["id"], b["id"]]
    assert ids(store.list(group=first)) == [a["id"]]
    assert ids(store.list(limit=1)) == [c["id"]]
    assert store.list()[0]["blob"] is True and store.list()[0]["undone"] is False


def test_bad_arguments_are_refused(store, work):
    with pytest.raises(CheckpointError) as caught:
        store.restore()
    assert caught.value.code == "invalid_arguments"
    with pytest.raises(CheckpointError) as caught:
        store.save(work / "a.txt", group=store.begin(), action="rename")
    assert caught.value.code == "invalid_arguments"
    with pytest.raises(CheckpointError) as caught:
        store.restore(entry_id="nope")
    assert caught.value.code == "not_found"


def edit(store, path, data, group=None, action="write"):
    """What an edit tool does: save, change the file, settle."""
    entry = store.save(path, group=group or store.begin(), action=action)
    if data is None:
        os.unlink(path)
    else:
        path.write_bytes(data)
    store.settle(entry["id"])
    return entry


def test_group_restore_puts_back_every_file_of_one_call(store, work):
    a, b, c = work / "a.txt", work / "b.txt", work / "c.txt"
    a.write_bytes(b"a0")
    b.write_bytes(b"b0")
    group = store.begin("apply_patch")
    edit(store, a, b"a1", group, "apply_patch")
    edit(store, b, None, group, "apply_patch")
    edit(store, c, b"c1", group, "apply_patch")
    edit(store, a, b"a2", group, "apply_patch")  # the earliest entry for a wins
    result = store.restore(group=group)
    assert (a.read_bytes(), b.read_bytes(), c.exists()) == (b"a0", b"b0", False)
    assert sorted((r["path"], r["result"]) for r in result["restored"]) == [
        (str(a), "written"), (str(b), "written"), (str(c), "deleted")]
    assert store.list(group=group)[0]["label"] == "apply_patch"


def test_a_restore_can_itself_be_undone(store, work):
    f = work / "a.txt"
    f.write_bytes(b"old")
    entry = edit(store, f, b"new")
    undo_group = store.restore(entry_id=entry["id"])["undo_group"]
    assert [e["action"] for e in store.list(group=undo_group)] == ["restore"]
    store.restore(group=undo_group)
    assert f.read_bytes() == b"new"


def test_undo_steps_back_one_edit_per_call_and_survives_a_restart(tmp_path, work):
    store = CheckpointStore(tmp_path / "ck")
    f = work / "a.txt"
    f.write_bytes(b"v0")
    first = edit(store, f, b"v1")
    second = edit(store, f, b"v2")
    undone = store.undo(f)
    assert f.read_bytes() == b"v1" and undone["undone"] == second["id"]
    # Reverting the undo makes that edit undoable again.
    store.restore(group=undone["undo_group"])
    assert f.read_bytes() == b"v2"
    assert store.undo(f)["undone"] == second["id"] and f.read_bytes() == b"v1"
    again = CheckpointStore(tmp_path / "ck")
    assert again.undo(f)["undone"] == first["id"] and f.read_bytes() == b"v0"
    assert [e["undone"] for e in again.list(path=f) if e["action"] != "restore"] == [True, True]
    with pytest.raises(CheckpointError) as caught:
        again.undo(f)
    assert caught.value.code == "not_found"


def test_restore_flags_a_file_changed_after_its_edit(store, work):
    later, kept, unsettled = work / "later.txt", work / "kept.txt", work / "unsettled.txt"
    for f in (later, kept, unsettled):
        f.write_bytes(b"0")
    group = store.begin()
    edit(store, later, b"1", group)
    edit(store, kept, b"1", group)
    store.save(unsettled, group=group, action="write")
    unsettled.write_bytes(b"1")
    later.write_bytes(b"someone else")
    flags = {r["path"]: r.get("overwrote_later_changes") for r in store.restore(group=group)["restored"]}
    assert flags == {str(later): True, str(kept): None, str(unsettled): None}
    assert later.read_bytes() == b"0"


def test_restore_refuses_when_a_needed_backup_is_gone(store, work):
    a, b = work / "a.txt", work / "b.txt"
    a.write_bytes(b"a0")
    b.write_bytes(b"b0")
    group = store.begin()
    lost = edit(store, a, b"a1", group)
    edit(store, b, b"b1", group)
    os.unlink(store.root / "blobs" / lost["sha256"][:2] / lost["sha256"])
    assert store.list(path=a)[0]["blob"] is False
    with pytest.raises(CheckpointError) as caught:
        store.restore(group=group)
    assert caught.value.code == "blob_missing"
    assert (a.read_bytes(), b.read_bytes()) == (b"a1", b"b1")


def test_read_only_files_are_restored_and_deleted(store, work):
    f, made = work / "ro.txt", work / "made.txt"
    f.write_bytes(b"before")
    entry = edit(store, f, b"after")
    os.chmod(f, 0o444)
    created = edit(store, made, b"new")
    os.chmod(made, 0o444)
    try:
        store.restore(entry_id=entry["id"])
        store.restore(entry_id=created["id"])
        assert f.read_bytes() == b"before" and not made.exists()
    finally:
        for p in (f, made):
            if p.exists():
                os.chmod(p, 0o666)


@pytest.mark.skipif(os.name != "nt", reason="Windows paths are case-insensitive")
def test_keys_ignore_case_on_windows(store, work):
    f = work / "File.TXT"
    f.write_bytes(b"v0")
    entry = edit(store, f, b"v1")
    lower = str(f).lower()
    assert entry["key"] == entry["key"].lower() and entry["path"] == str(f)
    assert [e["id"] for e in store.list(path=lower)] == [entry["id"]]
    store.undo(str(f).upper())
    assert f.read_bytes() == b"v0"
