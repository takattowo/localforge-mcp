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
