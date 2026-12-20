"""File checkpoints: backups taken before LocalForge changes a file, undo and restore."""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import pytest
from agent_runtime import checkpoints
from agent_runtime.checkpoints import CheckpointError, CheckpointStore


def sha(data):
    return hashlib.sha256(data).hexdigest()


def blob_files(store):
    return sorted(p.name for p in (store.root / "blobs").glob("*/*"))


@pytest.fixture
def store(tmp_path):
    store = CheckpointStore(tmp_path / "ck")
    yield store
    store.close()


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


def test_list_runs_its_where_check_without_holding_up_other_calls(store, work):
    edit(store, work / "a.txt", b"x")
    blocked = []

    def where(path):  # a slow policy check: another thread's call must not wait for it
        other = threading.Thread(target=store.stats)
        other.start()
        other.join(5)
        blocked.append(other.is_alive())
        return True

    assert len(store.list(where=where)) == 1 and blocked == [False]


def test_group_paths_names_each_file_of_a_group_once(store, work):
    a, b = work / "a.txt", work / "b.txt"
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    group = store.begin()
    for f in (a, b, a):
        store.save(f, group=group, action="apply_patch")
    assert store.group_paths(group) == [str(a), str(b)]
    assert store.group_paths("g-none") == []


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
    # Reverting the undo makes that edit undoable again; the next undo reverts that revert.
    revert = store.restore(group=undone["undo_group"])
    assert f.read_bytes() == b"v2"
    assert store.undo(f)["undone"] == store.list(group=revert["undo_group"])[0]["id"] and f.read_bytes() == b"v1"
    store.close()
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


class Clock:
    """The store's wall clock (now) and monotonic source (mono). A step back moves only now."""

    def __init__(self, now=4_000_000_000.0):  # past any real file time, for the 1-hour blob rule
        self.now = now
        self.mono = 1000.0

    def __call__(self):
        return self.now

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.now += seconds
        self.mono += seconds


DAY = 86400


def test_prune_drops_entries_past_the_age_limit_and_their_blobs(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", clock=clock, monotonic=clock.monotonic)
    old, shared, new = work / "old.txt", work / "shared.txt", work / "new.txt"
    old.write_bytes(b"old only")
    shared.write_bytes(b"both")
    new.write_bytes(b"new only")
    store.save(old, group=store.begin(), action="write")
    store.save(shared, group=store.begin(), action="write")
    clock.advance(8 * DAY)
    keep_shared = store.save(shared, group=store.begin(), action="write")
    keep_new = store.save(new, group=store.begin(), action="write")
    assert store.prune() == {"entries_removed": 2, "blobs_removed": 1, "entries": 2, "bytes": 12}
    assert [e["id"] for e in store.list()] == [keep_new["id"], keep_shared["id"]]
    assert blob_files(store) == sorted([sha(b"both"), sha(b"new only")])
    # The rewritten index holds just the kept entries, settled state and undo marks included.
    new.write_bytes(b"edited")
    store.settle(keep_new["id"])
    store.undo(new)
    assert new.read_bytes() == b"new only"
    clock.advance(DAY)
    store.prune()
    store.close()
    again = CheckpointStore(tmp_path / "ck", clock=clock, monotonic=clock.monotonic)
    assert [e["undone"] for e in again.list(path=new) if e["action"] != "restore"] == [True]
    assert again.list(path=shared)[0]["id"] == keep_shared["id"]


def test_prune_drops_the_oldest_entries_past_the_size_limit(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock, monotonic=clock.monotonic)
    saved = []
    for name in ("a", "b", "c"):
        (work / name).write_bytes(name.encode() * 6)
        saved.append(store.save(work / name, group=store.begin(), action="write"))
        clock.advance(1)
    clock.advance(60)  # a group saved to in the last minute may be a call still saving: prune leaves it
    assert store.prune()["entries_removed"] == 2
    assert [e["id"] for e in store.list()] == [saved[2]["id"]]
    assert blob_files(store) == [sha(b"cccccc")]


def test_a_prune_retries_an_index_replace_windows_refuses_once(tmp_path, work, monkeypatch):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b"):
        (work / name).write_bytes(name.encode() * 6)
        store.save(work / name, group=store.begin(), action="write")
    clock.advance(60)
    real, calls = os.replace, []

    def flaky(src, dst):
        calls.append(dst)
        if len(calls) == 1:  # what a virus scanner holding the just-written index looks like
            raise PermissionError(13, "Access is denied")
        return real(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    assert store.prune()["entries_removed"] == 1
    assert len(calls) == 2


def test_prune_drops_whole_groups_oldest_first(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=1000, clock=clock, monotonic=clock.monotonic)
    groups = []
    for tag, count, size in (("big", 5, 30), ("small", 5, 10), ("newest", 1, 10)):
        group = store.begin()
        for i in range(count):
            f = work / f"{tag}{i}"
            f.write_bytes((f"{tag}{i}".encode() * size)[:size])
            store.save(f, group=group, action="apply_patch")
        groups.append(group)
        clock.advance(1)
    store.max_bytes = 100  # checkpoint_max_bytes lowered since: save keeps each group within it
    # 210 bytes: dropping "big" whole gets to 60, so "small" stays whole too.
    assert store.prune()["entries_removed"] == 5
    assert [len(store.list(group=g)) for g in groups] == [0, 5, 1]


def test_prune_drops_even_the_newest_group_once_it_alone_is_over_max_bytes(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=1000, clock=clock, monotonic=clock.monotonic)
    older, newest = store.begin(), store.begin()
    (work / "old").write_bytes(b"o" * 10)
    store.save(work / "old", group=older, action="write")
    for i in range(3):
        (work / f"n{i}").write_bytes(b"%d" % i * 60)
        store.save(work / f"n{i}", group=newest, action="apply_patch")  # 180 bytes, over max_bytes alone
    store.max_bytes = 100  # checkpoint_max_bytes lowered since
    clock.advance(8 * DAY)
    assert store.prune()["entries_removed"] == 4
    assert store.list() == [] and blob_files(store) == []
    (work / "small").write_bytes(b"s" * 90)
    store.save(work / "small", group=store.begin(), action="write")
    clock.advance(8 * DAY)
    assert store.prune()["entries_removed"] == 0  # a newest group within max_bytes stays, however old


def test_an_oversized_newest_group_does_not_take_older_groups_with_it(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=1000, clock=clock, monotonic=clock.monotonic)
    (work / "old").write_bytes(b"o" * 10)
    older = store.save(work / "old", group=store.begin(), action="write")
    clock.advance(1)
    newest = store.begin()
    for i in range(3):
        (work / f"n{i}").write_bytes(b"%d" % i * 60)
        store.save(work / f"n{i}", group=newest, action="apply_patch")  # 180 bytes
    store.max_bytes = 100  # checkpoint_max_bytes lowered since: that group alone is over it
    assert store.prune()["entries_removed"] == 3
    assert [e["id"] for e in store.list()] == [older["id"]]


def test_a_save_that_would_put_its_group_over_max_bytes_is_skipped_so_prune_never_splits_it(tmp_path, work, monkeypatch):
    monkeypatch.setattr(checkpoints, "PRUNE_EVERY", 1)
    store = CheckpointStore(tmp_path / "ck", max_bytes=12, max_file_bytes=12)
    group, saved = store.begin(), []
    for i in range(5):
        (work / f"f{i}").write_bytes(b"%d" % i * 4)
        saved.append(store.save(work / f"f{i}", group=group, action="apply_patch"))
    assert [s.get("skipped") for s in saved] == [None, None, None, "too_large_group", "too_large_group"]
    assert sorted(e["path"] for e in store.list()) == [str(work / f"f{i}") for i in range(3)]
    store.close()


def test_a_prune_for_space_leaves_a_group_still_being_saved_whole(tmp_path, work, monkeypatch):
    monkeypatch.setattr(checkpoints, "PRUNE_EVERY", 1)
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=1000, clock=clock, monotonic=clock.monotonic)
    a, b = store.begin(), store.begin()
    for name, group, size in (("a1", a, 600), ("b1", b, 500), ("a2", a, 100)):
        (work / name).write_bytes(name.encode() * (size // 2))
        assert "id" in store.save(work / name, group=group, action="apply_patch")
    assert sorted(e["path"] for e in store.list(group=a)) == [str(work / "a1"), str(work / "a2")]
    assert store._tally[a][1:] == (700, 2)  # what the next save of a checks its limits against
    store.close()


def test_a_restore_too_big_to_keep_its_own_backup_is_refused_and_writes_nothing(tmp_path, work):
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, max_file_bytes=10)
    a, b = work / "a", work / "b"
    a.write_bytes(b"a0")
    b.write_bytes(b"b0")
    group = store.begin()
    edit(store, a, b"a" * 6, group)
    edit(store, b, b"b" * 6, group)
    with pytest.raises(CheckpointError) as caught:
        store.restore(group=group)  # its own backup of the two files is 12 bytes
    assert caught.value.code == "restore_failed" and caught.value.message.startswith("nothing was restored")
    assert caught.value.message.endswith("restore single checkpoints, or raise checkpoint_max_bytes")
    assert (a.read_bytes(), b.read_bytes()) == (b"a" * 6, b"b" * 6) and len(store.list()) == 2
    store.close()


def test_a_restore_counts_only_the_files_it_must_back_up_against_max_bytes(tmp_path, work):
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, max_file_bytes=10)
    a, b = work / "a", work / "b"
    a.write_bytes(b"a0")
    b.write_bytes(b"b" * 6)
    group = store.begin()
    edit(store, a, b"a" * 6, group)
    edit(store, b, b"B" * 6, group)
    b.write_bytes(b"b" * 6)  # changed back by hand: already what its backup holds, so nothing to back up
    restored = store.restore(group=group)["restored"]
    assert {os.path.basename(r["path"]): r["result"] for r in restored} == {"a": "written", "b": "unchanged"}
    assert a.read_bytes() == b"a0"
    store.close()


def test_prune_caps_the_entry_count_by_whole_groups(tmp_path, work, monkeypatch):
    monkeypatch.setattr(checkpoints, "MAX_ENTRIES", 3)
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", clock=clock, monotonic=clock.monotonic)
    (work / "a").write_bytes(b"a")
    groups = []
    for count in (2, 1, 2):
        group = store.begin()
        for _ in range(count):
            store.save(work / "a", group=group, action="write")
        groups.append(group)
    clock.advance(60)
    assert store.prune()["entries_removed"] == 2
    assert [len(store.list(group=g)) for g in groups] == [0, 1, 2]


def test_a_save_recreates_a_deleted_blobs_folder(store, work):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    shutil.rmtree(store.root / "blobs")
    entry = edit(store, f, b"v1")
    store.restore(entry_id=entry["id"])
    assert f.read_bytes() == b"v0"


def test_restore_refuses_a_damaged_backup_and_leaves_the_file(store, work):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    entry = edit(store, f, b"v1")
    (store.root / "blobs" / entry["sha256"][:2] / entry["sha256"]).write_bytes(b"")
    with pytest.raises(CheckpointError) as caught:
        store.restore(entry_id=entry["id"])
    assert caught.value.code == "blob_corrupt"
    assert f.read_bytes() == b"v1" and [p.name for p in work.iterdir()] == ["a.txt"]


def test_restore_refuses_when_the_current_file_is_too_large_to_back_up(tmp_path, work):
    store = CheckpointStore(tmp_path / "ck", max_file_bytes=10)
    f = work / "a.txt"
    f.write_bytes(b"small")
    entry = edit(store, f, b"x" * 50)
    with pytest.raises(CheckpointError) as caught:
        store.restore(entry_id=entry["id"])
    assert caught.value.code == "restore_failed" and "too large to back up" in caught.value.message
    assert f.read_bytes() == b"x" * 50
    store.close()


def test_a_failed_backup_stops_a_group_restore_at_that_file(store, work, monkeypatch):
    a, b = work / "a.txt", work / "b.txt"
    a.write_bytes(b"a0")
    b.write_bytes(b"b0")
    group = store.begin()
    edit(store, a, b"a1", group)
    edit(store, b, b"b1", group)
    real_save = store.save

    def save(path, **kwargs):
        if str(path) == str(b):
            return {"skipped": "error", "error": "OSError: disk full"}
        return real_save(path, **kwargs)

    monkeypatch.setattr(store, "save", save)
    with pytest.raises(CheckpointError) as caught:
        store.restore(group=group)
    assert caught.value.code == "restore_failed" and f"Restored before it: {a};" in caught.value.message
    assert (a.read_bytes(), b.read_bytes()) == (b"a0", b"b1")


def test_a_restore_that_fails_before_backing_anything_up_offers_no_undo_group(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"a0")
    entry = edit(store, f, b"a1")
    monkeypatch.setattr(store, "save", lambda path, **kwargs: {"skipped": "error", "error": "OSError: disk full"})
    with pytest.raises(CheckpointError) as caught:
        store.restore(entry_id=entry["id"])
    assert "puts those back" not in caught.value.message and caught.value.undo_group is None
    assert f.read_bytes() == b"a1"


def test_restore_writes_nothing_when_a_parent_folder_is_now_a_file(store, work):
    x, y = work / "x.txt", work / "sub" / "y.txt"
    y.parent.mkdir()
    x.write_bytes(b"x0")
    y.write_bytes(b"y0")
    group = store.begin()
    edit(store, x, b"x1", group)
    edit(store, y, b"y1", group)
    shutil.rmtree(work / "sub")
    (work / "sub").write_bytes(b"a file now")
    with pytest.raises(CheckpointError) as caught:
        store.restore(group=group)
    assert caught.value.code == "restore_failed" and "nothing was restored" in caught.value.message
    assert x.read_bytes() == b"x1"


def test_a_prune_due_during_a_group_restore_waits_until_it_ends(tmp_path, work, monkeypatch):
    monkeypatch.setattr(checkpoints, "PRUNE_EVERY", 1)
    clock = Clock()  # blobs look old enough to sweep
    store = CheckpointStore(tmp_path / "ck", max_bytes=12, clock=clock, monotonic=clock.monotonic)
    files = [work / f"f{i}" for i in range(3)]
    group = store.begin()
    for i, f in enumerate(files):
        f.write_bytes(b"%d" % i * 4)
        edit(store, f, b"new%d" % i, group)
    assert len(store.restore(group=group)["restored"]) == 3
    assert [f.read_bytes() for f in files] == [b"0000", b"1111", b"2222"]
    store.close()


@pytest.mark.parametrize("how", ["restore", "undo"])
def test_a_prune_between_picking_a_restore_target_and_writing_it_waits(tmp_path, work, monkeypatch, how):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", clock=clock, monotonic=clock.monotonic)
    f = work / "new.txt"
    made = edit(store, f, b"made")  # existed: False, so a dropped entry has no blob to miss
    clock.advance(8 * DAY)  # its group is past the age limit now
    edit(store, work / "other.txt", b"x")  # a newer group, so made's is not the newest
    real, seen = store._restore, []

    def late(*args, **kwargs):
        seen.append(store.prune())  # another thread's prune, just after the targets were picked
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "_restore", late)
    result = store.restore(entry_id=made["id"]) if how == "restore" else store.undo(f)
    assert result["restored"][0]["result"] == "deleted" and not f.exists()
    assert seen == [{"skipped": "restore_running"}]
    assert store.list(group=made["group"]) == []  # the prune it held back ran once the restore ended
    store.close()


def test_a_restore_or_undo_that_finds_nothing_leaves_pruning_running(store, work):
    f = work / "a.txt"
    f.write_bytes(b"same")
    edit(store, f, b"same")  # an undo of it would change nothing
    for attempt in (lambda: store.restore(entry_id="none"), lambda: store.restore(group="none"),
                    lambda: store.undo(work / "never.txt"), lambda: store.undo(f)):
        with pytest.raises(CheckpointError) as caught:
            attempt()
        assert caught.value.code == "not_found"
    assert "skipped" not in store.prune()


def test_a_restore_flushes_the_file_to_disk_before_it_replaces_the_old_one(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"seventeen bytes!!")
    edit(store, f, b"v2")
    events, fsync, replace = [], os.fsync, os.replace

    def synced(fd):
        events.append(("fsync", os.fstat(fd).st_size))
        return fsync(fd)

    def replaced(src, dst):
        events.append(("replace", os.fspath(dst)))
        return replace(src, dst)

    monkeypatch.setattr(os, "fsync", synced)
    monkeypatch.setattr(os, "replace", replaced)
    store.undo(f)
    assert f.read_bytes() == b"seventeen bytes!!"
    at = events.index(("replace", str(f)))
    assert events[at - 1] == ("fsync", 17)  # a power cut can't leave a truncated file in its place


def test_a_backup_record_is_on_disk_before_the_edit_goes_ahead(store, work, monkeypatch):
    synced, fsync = [], os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), fsync(fd)))
    f = work / "new.txt"
    entry = store.save(f, group=store.begin(), action="write")  # no file yet: no blob to write
    assert len(synced) == 1
    f.write_bytes(b"x")
    store.settle(entry["id"])
    assert len(synced) == 1  # a lost settle only costs the overwrote_later_changes flag
    store.save(f, group=store.begin(), action="write")
    assert len(synced) == 2  # the entry only: a blob a crash cut short fails restore's sha256 check


def test_a_save_replaces_a_damaged_blob_of_the_same_size(store, work):
    f = work / "a.txt"
    f.write_bytes(b"good")
    first = store.save(f, group=store.begin(), action="write")
    blob = store.root / "blobs" / first["sha256"][:2] / first["sha256"]
    os.chmod(blob, stat.S_IWRITE | stat.S_IREAD)
    blob.write_bytes(b"bad!")
    again = store.save(f, group=store.begin(), action="write")
    f.write_bytes(b"changed")
    store.restore(entry_id=again["id"])
    assert f.read_bytes() == b"good"


def test_a_deferred_prune_that_fails_does_not_fail_the_restore(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    entry = edit(store, f, b"v1")
    real = store._restore

    def late(*args, **kwargs):
        store.prune()  # due now: it runs as the restore ends
        monkeypatch.setattr(store, "prune", lambda: 1 / 0)
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "_restore", late)
    assert store.restore(entry_id=entry["id"])["restored"][0]["result"] == "written" and f.read_bytes() == b"v0"


def test_a_temp_file_windows_holds_does_not_hide_why_a_restore_failed(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"good")
    entry = edit(store, f, b"v1")
    blob = store.root / "blobs" / entry["sha256"][:2] / entry["sha256"]
    os.chmod(blob, stat.S_IWRITE | stat.S_IREAD)
    blob.write_bytes(b"bad!")
    unlink = os.unlink

    def held(path, *args, **kwargs):
        if os.path.basename(path).startswith(".localforge-"):
            raise PermissionError(13, "Access is denied", path)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", held)
    with pytest.raises(CheckpointError) as caught:
        store.restore(entry_id=entry["id"])
    assert caught.value.code == "blob_corrupt" and f.read_bytes() == b"v1"


def test_undo_after_a_restore_undoes_the_restore_then_steps_back(store, work):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    e1 = edit(store, f, b"v1")
    edit(store, f, b"v2")
    store.restore(entry_id=e1["id"])
    assert f.read_bytes() == b"v0"
    seen = []
    for _ in range(3):
        store.undo(f)
        seen.append(f.read_bytes())
    assert seen == [b"v2", b"v1", b"v0"]
    with pytest.raises(CheckpointError):
        store.undo(f)


def test_undo_after_a_group_restore_reverts_only_that_file(store, work):
    a, b = work / "a.txt", work / "b.txt"
    a.write_bytes(b"a0")
    b.write_bytes(b"b0")
    group = store.begin()
    edit(store, a, b"a1", group)
    edit(store, b, b"b1", group)
    store.restore(group=group)
    store.undo(a)
    assert (a.read_bytes(), b.read_bytes()) == (b"a1", b"b0")
    assert [e["undone"] for e in store.list(group=group)] == [True, False]  # b's entry, then a's


def test_undo_skips_a_checkpoint_whose_edit_never_happened(store, work):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    e1 = edit(store, f, b"v1")
    e2 = store.save(f, group=store.begin(), action="replace_text")  # its edit then failed
    assert store.undo(f)["undone"] == e1["id"] and f.read_bytes() == b"v0"
    records = [json.loads(line) for line in (store.root / "index.jsonl").read_text().splitlines()]
    marks = [r for r in records if "undone" in r]
    assert len(marks) == 1 and {e1["id"], e2["id"]} <= set(marks[0]["undone"])


def test_undo_with_nothing_to_change_marks_nothing(store, work):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    store.save(f, group=store.begin(), action="write")  # its edit failed
    with pytest.raises(CheckpointError) as caught:
        store.undo(f)
    assert caught.value.code == "not_found" and "matches it as it is now" in caught.value.message
    assert store.list()[0]["undone"] is False


def test_the_index_reads_both_forms_of_undo_mark(tmp_path, work):
    store = CheckpointStore(tmp_path / "ck")
    f = work / "a.txt"
    f.write_bytes(b"v0")
    a = store.save(f, group=store.begin(), action="write")
    b = store.save(f, group=store.begin(), action="write")
    store.close()
    with open(store.root / "index.jsonl", "a") as handle:
        handle.write(json.dumps({"undone": a["id"], "by": "g1"}) + "\n" + json.dumps({"undone": [b["id"]], "by": "g2"}) + "\n")
    again = CheckpointStore(tmp_path / "ck")
    assert [e["undone"] for e in again.list()] == [True, True] and again.stats()["bad_lines"] == 0
    again.close()


def test_an_undo_whose_mark_cannot_be_written_warns_and_the_next_undo_skips_it(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    e1 = edit(store, f, b"v1")
    edit(store, f, b"v2")
    real = store._append

    def no_marks(record):
        if "undone" in record:
            raise OSError(28, "No space left on device")
        return real(record)

    monkeypatch.setattr(store, "_append", no_marks)
    result = store.undo(f)
    assert f.read_bytes() == b"v1" and "couldn't be recorded" in result["warning"]
    monkeypatch.undo()
    assert store.undo(f)["undone"] == e1["id"] and f.read_bytes() == b"v0"


def move(store, src, dst):
    """What a move does: save both ends in one group, rename, settle both."""
    group = store.begin("move")
    ends = [store.save(src, group=group, action="move_source"), store.save(dst, group=group, action="move_destination")]
    os.rename(src, dst)
    for end in ends:
        store.settle(end["id"])


@pytest.mark.parametrize("end", ["destination", "source"])
def test_undo_of_either_end_of_a_move_puts_the_whole_move_back(store, work, end):
    a, b = work / "a.txt", work / "b.txt"
    a.write_bytes(b"moved")
    move(store, a, b)
    result = store.undo(b if end == "destination" else a)
    assert a.read_bytes() == b"moved" and not b.exists()
    assert sorted(r["path"] for r in result["restored"]) == [str(a), str(b)]


def test_a_file_edited_twice_in_one_call_is_not_flagged_as_changed_later(store, work):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    group = store.begin()
    edit(store, f, b"v1", group)
    edit(store, f, b"v2", group)
    restored = store.restore(group=group)["restored"]
    assert f.read_bytes() == b"v0" and "overwrote_later_changes" not in restored[0]


def test_restoring_an_unchanged_file_puts_its_permissions_back(store, work):
    f = work / "a.txt"
    f.write_bytes(b"same")
    entry = store.save(f, group=store.begin(), action="write")
    os.chmod(f, 0o444)
    try:
        assert store.restore(entry_id=entry["id"])["restored"][0]["result"] == "unchanged"
        assert os.stat(f).st_mode & stat.S_IWRITE
    finally:
        os.chmod(f, 0o666)


def test_prune_sweeps_temp_files_a_crash_left_once_a_day_old(tmp_path):
    store = CheckpointStore(tmp_path / "ck")
    old_blob, old_index = store.root / "blobs" / ".tmp-old", store.root / ".index-old"
    fresh = store.root / "blobs" / ".tmp-fresh"
    for p in (old_blob, old_index, fresh):
        p.write_bytes(b"left over")
    day_ago = time.time() - 86400 - 60
    for p in (old_blob, old_index):
        os.utime(p, (day_ago, day_ago))
    store.prune()
    assert (old_blob.exists(), old_index.exists(), fresh.exists()) == (False, False, True)
    store.close()


def test_a_restore_retries_when_windows_briefly_holds_the_file(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    entry = edit(store, f, b"v1")
    real, calls = os.replace, []

    def flaky(src, dst):
        if str(dst) == str(f) and not calls:  # a virus scanner still reading the file just written
            calls.append(dst)
            raise PermissionError(13, "Access is denied")
        return real(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    store.restore(entry_id=entry["id"])
    assert f.read_bytes() == b"v0" and calls


def test_a_new_store_prunes_and_saves_prune_every_200(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", clock=clock, monotonic=clock.monotonic)
    (work / "a").write_bytes(b"a")
    store.save(work / "a", group=store.begin(), action="write")
    kept = store.save(work / "a", group=store.begin(), action="write")
    clock.advance(8 * DAY)
    store.close()
    reopened = CheckpointStore(tmp_path / "ck", clock=clock, monotonic=clock.monotonic)
    assert [e["id"] for e in reopened.list()] == [kept["id"]]  # the newest group always stays
    reopened.close()
    store = CheckpointStore(tmp_path / "ck", max_bytes=4, clock=clock, monotonic=clock.monotonic)
    for i in range(199):
        (work / "a").write_bytes(b"x%d" % i)
        last = store.save(work / "a", group=store.begin(), action="write")
    assert len(store.list(limit=500)) == 200
    clock.advance(60)
    newest = store.save(work / "a", group=store.begin(), action="write")
    # The blobs total far over the 4-byte limit; the prune runs before the 200th save's entry is
    # added, and keeps only the newest group there was (x198, 4 bytes).
    assert [e["id"] for e in store.list(limit=500)] == [newest["id"], last["id"]]


def test_the_index_survives_a_restart_and_skips_a_corrupt_line(tmp_path, work):
    store = CheckpointStore(tmp_path / "ck")
    f = work / "a.txt"
    f.write_bytes(b"v0")
    entry = edit(store, f, b"v1")
    with open(store.root / "index.jsonl", "ab") as handle:
        handle.write(b'not json\n{"entry": {"id": "x"}}\n{"entry": {"id": "cut off')
    store.close()
    again = CheckpointStore(tmp_path / "ck")
    assert again.stats()["bad_lines"] == 3
    assert [e["id"] for e in again.list()] == [entry["id"]]
    assert again.list()[0]["after_sha256"] == sha(b"v1")
    # A save after the partial line starts on a line of its own.
    later = again.save(f, group=again.begin(), action="write")
    again.close()
    third = CheckpointStore(tmp_path / "ck")
    assert [e["id"] for e in third.list()] == [later["id"], entry["id"]]
    third.restore(entry_id=entry["id"])
    assert f.read_bytes() == b"v0"


def test_parallel_saves_from_8_threads_are_all_kept(tmp_path, work):
    store = CheckpointStore(tmp_path / "ck")
    shared = work / "shared.txt"
    shared.write_bytes(b"shared")
    errors, ids = [], []

    def worker(n):
        try:
            own = work / f"own{n}.txt"
            for i in range(25):
                own.write_bytes(b"%d-%d" % (n, i))
                group = store.begin()
                for path in (own, shared):
                    entry = store.save(path, group=group, action="write")
                    assert "id" in entry, entry
                    store.settle(entry["id"])
                    ids.append(entry["id"])
                store.list(limit=5)
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(set(ids)) == 400 and sorted(ids) == sorted(e["id"] for e in store.list(limit=1000))
    store.close()
    again = CheckpointStore(tmp_path / "ck")
    assert again.stats()["bad_lines"] == 0 and again.stats()["entries"] == 400
    assert again.stats()["blobs"] == 8 * 25 + 1
    assert not list((store.root / "blobs").glob(".tmp-*"))


def test_a_second_store_on_the_same_root_waits_until_the_first_closes(tmp_path, work):
    first = CheckpointStore(tmp_path / "ck")
    f = work / "a.txt"
    f.write_bytes(b"v0")
    kept = first.save(f, group=first.begin(), action="write")
    second = CheckpointStore(tmp_path / "ck")
    assert second.save(f, group=second.begin(), action="write") == {"skipped": "in_use"}
    assert second.settle(kept["id"]) == {"skipped": "in_use"}
    for call in (second.list, second.prune, lambda: second.undo(f), lambda: second.restore(entry_id=kept["id"]),
                 lambda: second.group_paths(kept["group"])):
        with pytest.raises(CheckpointError) as caught:
            call()
        assert caught.value.code == "in_use" and str(tmp_path / "ck") in caught.value.message
    first.close()
    later = second.save(f, group=second.begin(), action="write")
    assert [e["id"] for e in second.list()] == [later["id"], kept["id"]]
    second.close()


def test_prune_keeps_an_unreferenced_blob_younger_than_an_hour(tmp_path):
    store = CheckpointStore(tmp_path / "ck")
    stray = store.root / "blobs" / "ab" / ("ab" + "0" * 62)
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"another process's save in flight")
    assert store.prune()["blobs_removed"] == 0 and stray.exists()
    old = time.time() - 3700
    os.utime(stray, (old, old))
    assert store.prune()["blobs_removed"] == 1 and not stray.exists()


def test_a_failed_append_does_not_glue_the_next_record_to_its_partial_line(tmp_path, work, monkeypatch):
    store = CheckpointStore(tmp_path / "ck")
    f = work / "a.txt"
    f.write_bytes(b"v0")
    first = store.save(f, group=store.begin(), action="write")
    real_open, failed = open, []

    def half_writing_open(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        if mode == "a" and not failed:
            failed.append(file)
            write = handle.write

            def half(text):
                write(text[: len(text) // 2])
                raise OSError(28, "No space left on device")
            handle.write = half
        return handle

    monkeypatch.setattr(checkpoints, "open", half_writing_open, raising=False)
    assert store.save(f, group=store.begin(), action="write")["skipped"] == "error"
    later = store.save(f, group=store.begin(), action="write")
    store.close()
    again = CheckpointStore(tmp_path / "ck")
    assert [e["id"] for e in again.list()] == [later["id"], first["id"]]
    assert again.stats()["bad_lines"] == 1
    again.close()


def test_a_settle_whose_append_fails_leaves_the_entry_unsettled(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    entry = store.save(f, group=store.begin(), action="write")
    f.write_bytes(b"v1")

    def fail(record):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "_append", fail)
    assert store.settle(entry["id"])["skipped"] == "error"
    assert store.list()[0]["after_sha256"] is None


def test_settle_reports_a_file_it_cannot_read_instead_of_raising(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    entry = store.save(f, group=store.begin(), action="write")

    def denied(path):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(checkpoints, "_hash_file", denied)
    result = store.settle(entry["id"])
    assert result["skipped"] == "error" and "PermissionError" in result["error"]


def test_a_big_group_restore_reads_the_index_once_not_once_per_file(tmp_path, work, monkeypatch):
    root = tmp_path / "ck"
    (root / "blobs").mkdir(parents=True)
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    lines = []
    for n in range(50_000):
        path = str(work / f"f{n}")
        lines.append(json.dumps({"entry": {
            "id": f"{n:013d}", "group": "big" if n < 400 else f"g{n}", "time": stamp, "path": path, "key": path,
            "action": "write", "existed": False, "size": None, "sha256": None, "mode": None,
            "after_sha256": None, "settled": True, "undone": None}}))
    (root / "index.jsonl").write_text("\n".join(lines) + "\n")
    store = CheckpointStore(root)
    monkeypatch.setattr(store, "_restore_one", lambda entry, last, undo_group, own=None: {
        "path": entry["path"], "entry_id": entry["id"], "result": "deleted"})
    started = time.perf_counter()
    assert len(store.restore(group="big")["restored"]) == 400
    assert time.perf_counter() - started < 2  # about 13 s when each file rescans the index
    store.close()


def test_a_save_in_another_thread_does_not_wait_for_a_group_restore(store, work, monkeypatch):
    files = [work / f"f{i}" for i in range(3)]
    group = store.begin()
    for f in files:
        f.write_bytes(b"old")
        edit(store, f, b"new", group)
    other = work / "other.txt"
    other.write_bytes(b"o")
    saved, held_up = threading.Event(), []

    def do_save():
        store.save(other, group=store.begin(), action="write")
        saved.set()

    thread = threading.Thread(target=do_save)
    real = store._restore_one

    def slow(entry, last, undo_group, own=None):
        if not held_up:  # the first file: the save has to get through while the restore is still going
            thread.start()
            held_up.append(not saved.wait(2))
        return real(entry, last, undo_group, own)

    monkeypatch.setattr(store, "_restore_one", slow)
    assert len(store.restore(group=group)["restored"]) == 3
    thread.join(5)
    assert held_up == [False]


def test_undo_of_a_restore_whose_marks_were_lost_still_steps_back(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    e1 = edit(store, f, b"v1")
    e2 = edit(store, f, b"v2")
    store.restore(entry_id=e1["id"])
    real = store._append

    def no_marks(record):
        if "undone" in record:
            raise OSError(28, "No space left on device")
        return real(record)

    monkeypatch.setattr(store, "_append", no_marks)
    assert "couldn't be recorded" in store.undo(f)["warning"] and f.read_bytes() == b"v2"
    monkeypatch.undo()
    assert store.undo(f)["undone"] == e2["id"] and f.read_bytes() == b"v1"
    assert store.undo(f)["undone"] == e1["id"] and f.read_bytes() == b"v0"


def test_undo_of_a_move_that_stopped_halfway_finishes_it(store, work):
    a, b = work / "a.txt", work / "b.txt"
    a.write_bytes(b"moved")
    move(store, a, b)
    a.write_bytes(b"moved")  # an undo wrote the source back, then died before deleting the destination
    result = store.undo(a)
    assert a.read_bytes() == b"moved" and not b.exists()
    assert sorted(r["result"] for r in result["restored"]) == ["deleted", "unchanged"]


def test_undoing_a_restore_is_one_index_record_and_a_reload_agrees(tmp_path, work):
    store = CheckpointStore(tmp_path / "ck")
    f = work / "a.txt"
    f.write_bytes(b"v0")
    e1 = edit(store, f, b"v1")
    edit(store, f, b"v2")
    store.restore(entry_id=e1["id"])
    index = store.root / "index.jsonl"
    seen = len(index.read_text().splitlines())
    store.undo(f)
    marks = [r for r in map(json.loads, index.read_text().splitlines()[seen:]) if "undone" in r or "cleared" in r]
    assert len(marks) == 1
    state = [(e["id"], e["undone"]) for e in store.list(limit=100)]
    store.close()
    again = CheckpointStore(tmp_path / "ck")
    assert [(e["id"], e["undone"]) for e in again.list(limit=100)] == state
    again.close()


def test_undo_reports_a_file_it_cannot_read_instead_of_raising(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    edit(store, f, b"v1")

    def denied(path):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(checkpoints, "_hash_file", denied)
    with pytest.raises(CheckpointError) as caught:
        store.undo(f)
    assert caught.value.code == "restore_failed" and str(f) in caught.value.message


def test_a_failed_group_restore_names_what_it_did_in_fields_too(store, work, monkeypatch):
    a, b = work / "a.txt", work / "b.txt"
    a.write_bytes(b"a0")
    b.write_bytes(b"b0")
    group = store.begin()
    edit(store, a, b"a1", group)
    edit(store, b, b"b1", group)
    real_save = store.save

    def save(path, **kwargs):
        if str(path) == str(b):
            return {"skipped": "error", "error": "OSError: disk full"}
        return real_save(path, **kwargs)

    monkeypatch.setattr(store, "save", save)
    with pytest.raises(CheckpointError) as caught:
        store.restore(group=group)
    assert caught.value.restored == [str(a)]
    assert f"restore group {caught.value.undo_group} puts" in caught.value.message


def test_a_save_replaces_a_truncated_blob_of_the_same_content(store, work):
    f = work / "a.txt"
    f.write_bytes(b"old content")
    first = edit(store, f, b"new")
    store._blob(first["sha256"]).write_bytes(b"old")  # a crash left it short
    f.write_bytes(b"old content")
    second = store.save(f, group=store.begin(), action="write")
    f.write_bytes(b"newer")
    store.restore(entry_id=second["id"])
    assert f.read_bytes() == b"old content"


def test_a_save_retries_when_windows_briefly_holds_the_blob_it_places(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    real, calls = os.replace, []

    def flaky(src, dst):
        if f"{os.sep}blobs{os.sep}" in str(dst) and not calls:  # a virus scanner reading the copy just staged
            calls.append(dst)
            raise PermissionError(13, "Access is denied")
        return real(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    assert "id" in store.save(f, group=store.begin(), action="write") and calls


def test_a_save_retries_when_windows_briefly_holds_the_copy_it_drops(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    store.save(f, group=store.begin(), action="write")
    real, calls = os.unlink, []

    def flaky(path):
        if os.path.basename(str(path)).startswith(".tmp-") and not calls:
            calls.append(path)
            raise PermissionError(13, "Access is denied")
        return real(path)

    monkeypatch.setattr(os, "unlink", flaky)
    assert "id" in store.save(f, group=store.begin(), action="write") and calls


@pytest.mark.skipif(os.name != "nt", reason="read-only attributes block a replace on Windows only")
def test_a_read_only_file_stays_writable_while_a_restore_retries_the_replace(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    entry = edit(store, f, b"v1")
    os.chmod(f, 0o444)
    real, calls = os.replace, []

    def flaky(src, dst):
        if str(dst) == str(f):
            calls.append(dst)
            if not os.stat(dst).st_mode & stat.S_IWRITE or len(calls) == 2:  # read-only, then a scanner's hold
                raise PermissionError(13, "Access is denied")
        return real(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    try:
        store.restore(entry_id=entry["id"])
        assert f.read_bytes() == b"v0"
    finally:
        os.chmod(f, 0o666)


def test_a_closed_store_says_it_is_closed(tmp_path, work):
    store = CheckpointStore(tmp_path / "ck")
    f = work / "a.txt"
    f.write_bytes(b"v0")
    kept = store.save(f, group=store.begin(), action="write")
    store.close()
    assert store.save(f, group=store.begin(), action="write") == {"skipped": "in_use"}
    for call in (store.list, store.prune, lambda: store.undo(f), lambda: store.restore(entry_id=kept["id"]),
                 lambda: store.group_paths(kept["group"])):
        with pytest.raises(CheckpointError) as caught:
            call()
        assert caught.value.code == "in_use" and "store is closed" in caught.value.message


def test_restoring_a_file_changed_back_by_hand_gives_unchanged(store, work):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    entry = edit(store, f, b"v1")
    f.write_bytes(b"v0")
    assert [r["result"] for r in store.restore(entry_id=entry["id"])["restored"]] == ["unchanged"]


def test_a_failed_blob_copy_removes_its_temp_file(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")

    def broken(src, dst=None):
        dst.write(b"half")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(checkpoints, "_copy_hashed", broken)
    assert store.save(f, group=store.begin(), action="write")["skipped"] == "error"
    assert not list((store.root / "blobs").glob(".tmp-*"))


def test_a_restore_whose_mark_cannot_be_written_warns(store, work, monkeypatch):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    entry = edit(store, f, b"v1")
    real = store._append

    def no_marks(record):
        if "undone" in record:
            raise OSError(28, "No space left on device")
        return real(record)

    monkeypatch.setattr(store, "_append", no_marks)
    result = store.restore(entry_id=entry["id"])
    assert f.read_bytes() == b"v0" and result["warning"].startswith("the restore worked but couldn't be recorded")


def test_another_process_holding_the_root_keeps_this_one_out_until_it_exits(tmp_path, work):
    f = work / "a.txt"
    f.write_bytes(b"v0")
    code = ("import sys\nfrom agent_runtime.checkpoints import CheckpointStore\n"
            "store = CheckpointStore(sys.argv[1])\nprint('ready', flush=True)\nsys.stdin.readline()\n")
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    child = subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "ck")], cwd=repo,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    store = None
    try:
        assert child.stdout.readline().strip() == "ready"
        store = CheckpointStore(tmp_path / "ck")
        assert store.save(f, group=store.begin(), action="write") == {"skipped": "in_use"}
        child.stdin.write("\n")
        child.stdin.flush()
        child.wait(timeout=20)
        assert "id" in store.save(f, group=store.begin(), action="write")
    finally:
        child.kill()
        child.stdin.close()
        child.stdout.close()
        if store is not None:
            store.close()


def test_get_returns_one_entry_as_list_shows_it(store, work):
    f = work / "a.txt"
    f.write_bytes(b"a")
    entry = store.save(f, group=store.begin(), action="write")
    assert store.get(entry["id"]) == entry == store.list(path=f)[0]
    with pytest.raises(CheckpointError) as caught:
        store.get("nope")
    assert caught.value.code == "not_found"


def test_undo_paths_names_both_ends_of_every_move_of_a_file(store, work):
    a, b, c, d = (work / n for n in ("a.txt", "b.txt", "c.txt", "d.txt"))
    a.write_bytes(b"a")
    c.write_bytes(b"c")
    edit(store, c, b"c2")
    move(store, a, b)
    move(store, b, d)
    assert store.undo_paths(b) == [str(b), str(a), str(d)]
    assert store.undo_paths(c) == [str(c)]
    assert store.undo_paths(work / "never.txt") == [str(work / "never.txt")]
    # Every file the undo writes is among them.
    touched = {r["path"] for r in store.undo(d)["restored"]}
    assert touched <= set(store.undo_paths(d))


def test_a_restore_retries_a_delete_windows_briefly_refuses(store, work, monkeypatch):
    f = work / "new.txt"
    entry = edit(store, f, b"made")
    real, calls = os.unlink, []

    def flaky(path, *args, **kwargs):
        if str(path) == str(f) and not calls:  # a virus scanner still reading the file just written
            calls.append(path)
            raise PermissionError(13, "Access is denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", flaky)
    assert store.restore(entry_id=entry["id"])["restored"][0]["result"] == "deleted"
    assert not f.exists() and calls


def test_restore_size_check_stops_hashing_once_it_is_over_the_limit(tmp_path, work, monkeypatch):
    store = CheckpointStore(tmp_path / "ck", max_bytes=100)
    group = store.begin()
    files = [work / f"f{i}" for i in range(10)]
    for i, f in enumerate(files):
        f.write_bytes(b"old%02d" % i)
        edit(store, f, (b"new%02d" % i) * 12000, group)  # 60 KB each now: far over the 100
    hashed = []
    real = CheckpointStore._hash_now
    monkeypatch.setattr(CheckpointStore, "_hash_now", staticmethod(lambda p: hashed.append(p) or real(p)))
    with pytest.raises(CheckpointError) as caught:
        store.restore(group=group)
    assert caught.value.code == "restore_failed"
    assert "(at least 0.1 MB of current files)" in caught.value.message  # it stopped counting at the first file
    assert len(hashed) <= 4  # the first file already takes the total over 100
    store.close()


def test_prune_drops_groups_stamped_in_the_future_once_a_minute_has_passed(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b"):
        (work / name).write_bytes(name.encode() * 6)
        store.save(work / name, group=store.begin(), action="write")
        clock.advance(1)
    clock.now -= 1000  # the clock stepped back: both groups are stamped ahead
    clock.mono += 60  # a minute since the last save, by the clock that does not step
    assert store.prune()["entries_removed"] == 1
    store.close()


def test_a_prune_skipped_for_busy_groups_runs_at_the_first_save_after_a_minute(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b", "c"):
        (work / name).write_bytes(name.encode() * 6)
        store.save(work / name, group=store.begin(), action="write")
        clock.advance(1)
    assert store.prune()["entries_removed"] == 0  # every group saved to a moment ago
    (work / "d").write_bytes(b"d" * 6)
    store.save(work / "d", group=store.begin(), action="write")  # still within the minute
    assert len(store.list()) == 4
    clock.advance(61)
    (work / "e").write_bytes(b"e" * 6)
    store.save(work / "e", group=store.begin(), action="write")
    assert len(store.list()) == 2  # the newest group of the prune, and the save after it
    store.close()


def test_an_aged_group_kept_for_being_busy_is_pruned_at_the_first_save_after_a_minute(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b"):
        (work / name).write_bytes(name.encode())
        store.save(work / name, group=store.begin(), action="write")
        clock.advance(1)
    clock.now += 8 * DAY  # a wall-clock jump: both groups are past the age limit, a was saved to 1 s ago
    assert store.prune()["entries_removed"] == 0  # a is aged but busy, b is the newest group
    clock.advance(30)
    clock.mono += 40  # a was last saved to over a minute ago by the monotonic clock: no longer busy
    (work / "c").write_bytes(b"c")
    store.save(work / "c", group=store.begin(), action="write")  # a prune here would drop a: the retry is a minute out
    assert str(work / "a") in {e["path"] for e in store.list()}
    clock.advance(31)  # a minute since the prune, by the wall clock
    (work / "d").write_bytes(b"d")
    store.save(work / "d", group=store.begin(), action="write")  # no 200th save, no restart
    assert str(work / "a") not in {e["path"] for e in store.list()}
    store.close()


def test_an_aged_group_saved_to_again_before_the_retry_is_kept_and_the_retry_armed_again(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", clock=clock, monotonic=clock.monotonic)

    def paths():
        return {e["path"] for e in store.list()}

    def save(name, group):
        (work / name).write_bytes(name.encode())
        store.save(work / name, group=group, action="write")

    group_a = store.begin()
    save("a", group_a)
    clock.advance(1)
    save("b", store.begin())
    clock.advance(1)
    clock.now += 8 * DAY  # a wall-clock jump: a is aged but busy, b is the newest group, so the prune is retried
    assert store.prune()["entries_removed"] == 0
    clock.advance(30)
    save("a", group_a)  # saved to again before the retry
    clock.advance(1)
    save("x", store.begin())  # a is no longer the newest group
    clock.advance(29)
    clock.now += 8 * DAY  # a second jump ages a's new entry too, with a still busy by the monotonic clock
    save("y", store.begin())  # the retry: b went over its minute, a did not
    assert str(work / "a") in paths() and str(work / "b") not in paths()
    clock.advance(61)
    save("z", store.begin())  # the retry was armed again: now a is past its minute too
    assert str(work / "a") not in paths()
    store.close()


def test_a_prune_reads_the_monotonic_source_once(tmp_path, work):
    clock, reads = Clock(), []
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock,
                            monotonic=lambda: reads.append(1) or clock.monotonic())
    for name in ("a", "b", "c", "d"):
        (work / name).write_bytes(name.encode() * 6)
        store.save(work / name, group=store.begin(), action="write")
        clock.advance(1)
    clock.advance(61)
    reads.clear()
    assert store.prune()["entries_removed"] == 3  # busy was asked about every older group
    assert len(reads) == 1
    store.close()


def test_a_group_saved_to_before_and_after_a_clock_step_back_stays_busy(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=20, clock=clock, monotonic=clock.monotonic)
    a, b = store.begin(), store.begin()
    for name in ("a1", "a2", "b1", "b2"):
        (work / name).write_bytes(name.encode() * 3)
    b1 = store.save(work / "b1", group=b, action="write")
    clock.now -= 1000  # the clock stepped back while group B was being built
    store.save(work / "a1", group=a, action="write")
    store.save(work / "a2", group=a, action="write")
    b2 = store.save(work / "b2", group=b, action="write")
    assert store.prune()["entries_removed"] == 0  # both saved to a moment ago
    clock.advance(61)
    assert store.prune()["entries_removed"] == 2
    assert [e["id"] for e in store.list()] == [b2["id"], b1["id"]]  # A goes; B, saved to last, stays
    store.close()


def test_a_prune_for_space_never_drops_the_group_saved_to_last(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b"):
        (work / name).write_bytes(name.encode() * 6)
    store.save(work / "a", group=store.begin(), action="write")
    clock.advance(30)
    store.save(work / "b", group=store.begin(), action="write")
    clock.now -= 20  # stepped back: a looks busy, b is stamped ahead yet is the group saved to last
    assert store.prune()["entries_removed"] == 0
    store.close()


def test_a_prune_retry_still_runs_after_the_clock_steps_back(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b", "c"):
        (work / name).write_bytes(name.encode() * 6)
        store.save(work / name, group=store.begin(), action="write")
        clock.advance(1)
    assert store.prune()["entries_removed"] == 0  # busy groups leave it over the limit: a retry is due
    clock.now -= 3600
    clock.advance(61)
    (work / "d").write_bytes(b"d" * 6)
    store.save(work / "d", group=store.begin(), action="write")
    assert len(store.list()) == 2  # the retry ran: the group saved to last, and the save after it
    store.close()


def test_a_group_saved_to_moments_ago_stays_through_a_clock_step_back(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=20, clock=clock, monotonic=clock.monotonic)
    for name in ("x", "y"):
        (work / name).write_bytes(name.encode() * 12)
    x = store.save(work / "x", group=store.begin(), action="write")
    clock.now -= 5  # the clock steps back while the call that saved x is still going
    store.save(work / "y", group=store.begin(), action="write")
    assert store.prune()["entries_removed"] == 0  # x was saved to 0 s ago by the monotonic clock
    assert x["id"] in [e["id"] for e in store.list()]
    clock.advance(61)
    assert store.prune()["entries_removed"] == 1  # a minute on, it goes
    store.close()


def test_a_group_saved_to_moments_ago_stays_through_a_clock_step_forward(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=20, clock=clock, monotonic=clock.monotonic)
    for name in ("x", "y"):
        (work / name).write_bytes(name.encode() * 12)
    store.save(work / "x", group=store.begin(), action="write")
    clock.now += 3600  # a step forward: x's stamp now reads an hour old
    clock.mono += 1
    store.save(work / "y", group=store.begin(), action="write")
    assert store.prune()["entries_removed"] == 0
    store.close()


def test_entries_loaded_from_the_index_are_not_busy(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=20, clock=clock, monotonic=clock.monotonic)
    for name in ("x", "y"):
        (work / name).write_bytes(name.encode() * 12)
        store.save(work / name, group=store.begin(), action="write")
        clock.advance(1)
    store.close()
    again = CheckpointStore(tmp_path / "ck", max_bytes=20, clock=clock, monotonic=clock.monotonic)  # a new process: no call is mid-save
    assert len(again.list()) == 1  # its start-up prune dropped x
    again.close()


def test_a_clock_that_keeps_stepping_back_prunes_at_most_once_a_minute(tmp_path, work, monkeypatch):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b", "c"):
        (work / name).write_bytes(name.encode() * 6)
        store.save(work / name, group=store.begin(), action="write")
        clock.advance(1)
    assert store.prune()["entries_removed"] == 0  # busy groups leave it over the limit: a retry is due
    real, runs = store.prune, []
    monkeypatch.setattr(store, "prune", lambda: runs.append(1) or real())
    for i in range(10):
        clock.now -= 0.01  # each save sees the retry deadline a hair over a minute away; a, b, c stay busy
        (work / f"s{i}").write_bytes(b"s")
        store.save(work / f"s{i}", group=store.begin(), action="write")
    assert len(runs) == 1
    clock.advance(61)
    clock.now -= 3600
    store.save(work / "s0", group=store.begin(), action="write")
    assert len(runs) == 2
    store.close()


def test_a_clock_that_jumps_forward_every_save_prunes_at_most_once_a_minute(tmp_path, work, monkeypatch):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b", "c"):
        (work / name).write_bytes(name.encode() * 6)
        store.save(work / name, group=store.begin(), action="write")
        clock.advance(1)
    assert store.prune()["entries_removed"] == 0  # busy groups leave it over the limit: a retry is due
    real, runs = store.prune, []
    monkeypatch.setattr(store, "prune", lambda: runs.append(1) or real())
    for i in range(10):
        clock.now += 120  # each save finds the retry deadline passed; a, b, c stay busy
        clock.mono += 1
        (work / f"s{i}").write_bytes(b"s")
        store.save(work / f"s{i}", group=store.begin(), action="write")
    assert len(runs) == 1
    clock.advance(61)
    store.save(work / "s0", group=store.begin(), action="write")
    assert len(runs) == 2
    store.close()


def test_the_age_limit_leaves_a_group_a_call_is_still_building(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b"):
        (work / name).write_bytes(name.encode() * 6)
    a = store.save(work / "a", group=store.begin(), action="write")
    clock.advance(1)
    store.save(work / "b", group=store.begin(), action="write")
    clock.advance(2)  # a was saved to 3 s ago, by the clock that does not step
    clock.now += 8 * DAY  # the wall clock jumps past checkpoint_days
    assert store.prune()["entries_removed"] == 0
    assert a["id"] in [e["id"] for e in store.list()]
    clock.mono += 60
    assert store.prune()["entries_removed"] == 1  # a minute with no save to it: now it goes
    assert a["id"] not in [e["id"] for e in store.list()]
    store.close()


def test_a_prune_skipped_for_a_restore_does_not_hold_back_the_next_retry(tmp_path, work, monkeypatch):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b", "c"):
        (work / name).write_bytes(name.encode() * 6)
        store.save(work / name, group=store.begin(), action="write")
        clock.advance(1)
    assert store.prune()["entries_removed"] == 0  # busy groups leave it over the limit: a retry is due
    real, results = store.prune, []
    monkeypatch.setattr(store, "prune", lambda: results.append(real()) or results[-1])
    monkeypatch.setattr(checkpoints, "PRUNE_EVERY", 1)
    store._prune_paused = 1  # a restore is running
    (work / "d").write_bytes(b"d" * 6)
    store.save(work / "d", group=store.begin(), action="write")
    assert results == [{"skipped": "restore_running"}]
    store._prune_paused = 0
    monkeypatch.setattr(checkpoints, "PRUNE_EVERY", 1_000_000)
    clock.now += 120  # the retry is due, 1 monotonic second after the skipped prune
    clock.mono += 1
    (work / "e").write_bytes(b"e" * 6)
    store.save(work / "e", group=store.begin(), action="write")
    assert len(results) == 2 and "skipped" not in results[1]
    store.close()


def test_the_store_reads_the_monotonic_source_it_is_given_and_patches_no_global(tmp_path, work):
    clock = Clock()
    store = CheckpointStore(tmp_path / "ck", max_bytes=10, clock=clock, monotonic=clock.monotonic)
    for name in ("a", "b"):
        (work / name).write_bytes(name.encode() * 6)
        store.save(work / name, group=store.begin(), action="write")
        clock.advance(1)
    assert store.prune()["entries_removed"] == 0  # a was saved to 1 s ago, by the given source
    clock.mono += 60
    assert store.prune()["entries_removed"] == 1
    assert checkpoints.time.monotonic is time.monotonic  # the Clock patched nothing
    store.close()
