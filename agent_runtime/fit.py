"""Fitting a direct tools/call reply into max_reply_chars.

Quick shows a local tool's text block whole up to 20,000 characters, counted on the compact JSON as sent, and
past that only a preview. fit() sends a reply that fits as it is. Over the room it cuts the biggest parts first
(a water level: parts under it stay whole), each so its rest can be fetched: numbered read content at a line end
with next_line, byte-mode content at a line end, search results to the matches that fit, stdout/stderr to head
and tail, any other string to its head. Every cut string but numbered content is saved whole first, as raw text,
and its marker names the file and the line the rest starts on. Paths, ids, notes, hints and continuation keys
are never cut. A note leading the reply says what was cut.
"""
from __future__ import annotations
import json
import re

# A part cut below this holds little more than its marker: past it, lists are cut instead.
MIN_PART = 300
# Room kept for the note that leads a cut reply; the parts it names are listed up to NOTE_PARTS_CHARS.
NOTE_ROOM = 900
NOTE_PARTS_CHARS = 600
LEAD = "Cut to fit one reply ({room} characters at most): "
# The lead of a reply Quick shows as an error: it counts that escaped again, inside its envelope (see server.py).
ERROR_LEAD = "Cut to fit one reply ({room} characters at most, counted as Quick shows an error): "
NUMBERED = re.compile(r"(\d+)\t")
# The marker a line-mode read ends a cut line with (with the line's whole length, or without).
LINE_CUT_END = re.compile(r" ?\.\.\.\[line cut(?:: \d+ chars)?\]$")
# What a tool's own page keeps for its other keys and notes when it fits a direct call's room.
PAGE_KEYS = 700
# What execute's own clip puts between the head and tail it keeps.
STREAM_CUT = re.compile(r"\n\.\.\.\[\d+ bytes cut\]\.\.\.\n")
# Handles and guidance the caller passes back or follows.
KEEP_KEYS = {"cwd", "note", "hint", "notes", "label", "tool", "error_type", "reason"}
CURSORS = ("next_line", "next_offset", "next_page", "next_after")
# The lists a paged reply holds its page in: list and checkpoints entries, search results and counts.
PAGE_LISTS = ("entries", "checkpoints", "results", "counts")
# Where a reply holds data a program or an mcp server returned, which is no LocalForge page.
FOREIGN = ("value", "structuredContent")
BIG = 10 ** 12  # stands in for a line or byte number when sizing a marker
# Most files one reply saves (cut parts and the whole reply); past that a cut part says it is in the whole reply.
MAX_SAVES = 32
WHOLE = "result_path"


def size(value):
    """Characters of value as compact JSON, as the client counts them."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str))


def chars(text):
    """JSON characters of a string, without its quotes."""
    return len(json.dumps(text, ensure_ascii=False)) - 2


def head(text, limit):
    """Length of the longest start of text that takes at most limit JSON characters."""
    if chars(text) <= limit:
        return len(text)
    low, high = 0, min(len(text), max(0, limit))  # a character takes at least one
    while low < high:
        middle = (low + high + 1) // 2
        if chars(text[:middle]) <= limit:
            low = middle
        else:
            high = middle - 1
    return low


def tail(text, limit):
    """Start of the longest end of text that takes at most limit JSON characters."""
    if chars(text) <= limit:
        return 0
    low, high = max(0, len(text) - max(0, limit)), len(text)
    while low < high:
        middle = (low + high) // 2
        if chars(text[middle:]) <= limit:
            high = middle
        else:
            low = middle + 1
    return low


def _kept(key):
    return isinstance(key, str) and (key in KEEP_KEYS or key.endswith(("path", "_id")))


def _parts(node, where, out):
    """Every part of node that can be cut, as [kind, container, key, where, size]."""
    if isinstance(node, dict):
        owned = set()
        content = node.get("content")
        if isinstance(content, str) and isinstance(node.get("line_start"), int) and isinstance(node.get("line_end"), int) \
                and (not content or NUMBERED.match(content)):
            out.append(["lines", node, "content", where + "content", chars(content)])
            owned.add("content")
        elif isinstance(content, str) and isinstance(node.get("offset"), int) and "bytes_returned" in node:
            out.append(["bytes", node, "content", where + "content", chars(content)])
            owned.add("content")
        results = node.get("results")
        if "match_count" in node and isinstance(results, list) and all(
                isinstance(entry, dict) and isinstance(entry.get("matches"), list) for entry in results):
            out.append(["matches", node, "results", where + "results", size(results)])
            owned.add("results")
        for key in ("stdout", "stderr"):
            if isinstance(node.get(key), str):
                out.append(["stream", node, key, where + key, chars(node[key])])
                owned.add(key)
        for key, item in node.items():
            if key in owned or _kept(key):
                continue
            if isinstance(item, str):
                out.append(["text", node, key, f"{where}{key}", chars(item)])
            else:
                _parts(item, f"{where}{key}.", out)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            if isinstance(item, str):
                out.append(["text", node, index, f"{where[:-1]}[{index}]", chars(item)])
            else:
                _parts(item, f"{where[:-1]}[{index}].", out)
    return out


def level(sizes, excess):
    """The highest size h where cutting every part over h down to h saves at least excess characters."""
    low, high = 0, max(sizes, default=0)
    while low < high:
        middle = (low + high + 1) // 2
        if sum(s - middle for s in sizes if s > middle) >= excess:
            low = middle
        else:
            high = middle - 1
    return low


def _spilled(spill, text, suffix):
    try:
        return spill(text, suffix)
    except OSError:
        return None


def _rest_marker(path, line, byte, keep, total):
    if path is None:
        return f"...[cut: {keep} of {total} characters shown; saving the whole text failed]"
    if path == WHOLE:
        return f"...[cut: {keep} of {total} characters shown; the whole reply is in result_path]"
    return f"...[cut: whole in {path}, rest from line {line} (byte {byte})]"


def _line_end(text, keep):
    # A line end, when cutting there keeps at least half.
    newline = text.rfind("\n", 0, keep)
    return newline + 1 if newline >= 0 and newline + 1 >= keep // 2 else keep


def cut_match(match, limit):
    """A copy of one search match cut to about limit JSON characters: its context lines first, the farthest from the
    match first, then its text to its head, marked as a long line is."""
    match = dict(match)
    before, after = list(match.get("before") or []), list(match.get("after") or [])

    def trimmed():
        out = dict(match)
        if "before" in out:
            out["before"] = before
        if "after" in out:
            out["after"] = after
        return out
    while (before or after) and size(trimmed()) > limit:
        if len(before) > len(after):
            before.pop(0)
        else:
            after.pop()
    match = trimmed()
    text = match.get("text")
    if isinstance(text, str) and size(match) > limit:
        own = LINE_CUT_END.search(text)
        marker = own.group(0) if own else f"...[line cut: {len(text)} chars]"
        body = text[:own.start()] if own else text
        match["text"] = body[:head(body, max(0, limit - size({**match, "text": ""}) - chars(marker)))] + marker
    return match


def _cut(part, limit, save):
    """Cut one part to about limit JSON characters, in place; returns what the note says of it, or None.

    save(where, text, suffix) saves a cut part's whole text: its path, WHOLE, or None when saving failed.
    """
    kind, node, key, where, _ = part
    text = node[key]
    if kind == "lines":
        lines, used, keep = text.split("\n"), 0, 0
        for line in lines:
            used += chars(line) + (2 if keep else 0)
            if used > limit:
                break
            keep += 1
        if keep == len(lines):
            return None
        if not keep:
            # Not even the first line fits: it is cut too, as a long line is, and the read goes on after it.
            found = NUMBERED.match(lines[0])
            number = int(found.group(1)) if found else node["line_start"]
            prefix, body = lines[0][:found.end() if found else 0], lines[0][found.end() if found else 0:]
            own = LINE_CUT_END.search(body)
            marker = own.group(0) if own else f"...[line cut: {len(body)} chars]"
            body = body[:own.start()] if own else body
            node.update(content=prefix + body[:head(body, limit - chars(prefix) - len(marker))] + marker,
                        line_end=number, truncated=True)
            if len(lines) > 1 or "next_line" in node:
                node["next_line"] = number + 1
            return f"{where} (next_line continues)" if "next_line" in node else f"{where} (line {number} cut)"
        found = NUMBERED.match(lines[keep])
        first = int(found.group(1)) if found else node["line_start"] + keep
        node.update(content="\n".join(lines[:keep]), line_end=first - 1, next_line=first, truncated=True)
        return f"{where} (next_line continues)"
    if kind == "matches":
        total = sum(len(entry["matches"]) for entry in text)
        shown, used, out = 0, 2, []
        for entry in text:
            taken = []
            used += size(dict(entry, matches=[])) + (1 if out else 0)
            for match in entry["matches"]:
                cost = size(match) + (1 if taken else 0)
                if used + cost > limit:
                    if out or taken:
                        break
                    # Not even the first match fits: its context, then its text, is cut so it does and paging goes on.
                    match = cut_match(match, limit - used)
                    cost = size(match)
                taken.append(match)
                used += cost
            if not taken:
                break
            out.append({**entry, "matches": taken})
            shown += len(taken)
            if len(taken) < len(entry["matches"]):
                out[-1]["more_in_file"] = True
                break
        node[key], node["match_count"], node["truncated"] = out, shown, True
        if "total_matches" not in node and "total_matches_at_least" not in node:
            node["total_matches"] = total
        if shown == total:
            return f"{where} (a match's lines cut to fit)"
        if isinstance(node.get("offset"), int):
            # A page in path order (the search got an offset): the matches kept are its first ones.
            node["next_offset"] = node["offset"] + shown
            return f"{where} ({shown} of {total} matches; next_offset continues)"
        node.pop("next_offset", None)  # it would skip the matches cut here
        return (f"{where} ({shown} of {total} matches; page with offset 0, then each next_offset, "
                f"and max_results {max(shown, 1)})")
    if kind == "stream":
        named = f"{key}_path"
        path = node.get(named) if isinstance(node.get(named), str) else save(where, text, ".log")
        if path and path != WHOLE:
            node[named] = path
        if path == WHOLE:
            marker = "\n...[{} characters cut: the whole reply is in result_path]...\n"
        else:
            marker = "\n...[{} characters cut: whole in " + (named if path else "no file, saving it failed") + \
                     ", rest from line {}]...\n"
        budget = max(0, limit - chars(marker.format(BIG, BIG)))
        own = STREAM_CUT.search(text)
        first = head(text, budget // 4)
        if own:
            first = min(first, own.start())  # only the start of the saved output, so its line numbers hold
        last = max(first, tail(text, budget - chars(text[:first])))
        node[key] = text[:first] + marker.format(last - first, text.count("\n", 0, first) + 1) + text[last:]
        if f"{key}_truncated" in node:
            node[f"{key}_truncated"] = True
        return f"{where} (head and tail; whole in {WHOLE if path == WHOLE else named})" if path else \
            f"{where} (head and tail)"
    path = save(where, text, ".txt")
    keep = _line_end(text, head(text, max(0, limit - chars(_rest_marker(path, BIG, BIG, BIG, BIG)))))
    line = text.count("\n", 0, keep) + 1
    node[key] = text[:keep] + _rest_marker(path, line, len(text[:keep].encode("utf-8", "replace")), keep, len(text))
    if kind == "bytes":
        node["truncated"] = True
        # The page this part was ends where the file goes on; bytes_returned no longer says what is shown.
        end = node["offset"] + node.pop("bytes_returned")
        if isinstance(node.get("size"), int) and end < node["size"]:
            node["next_offset"] = end
            node[key] += f"\n...[the file goes on after this page: filesystem read offset {end} (next_offset)]"
        if node.get("offset") == 0:
            node[key] += f"\n...[the file's own rest: filesystem read line_start {line}]"
    told = {None: "saving it whole failed", WHOLE: "whole in result_path"}.get(path, "whole in the file its marker names")
    return f"{where} ({told})"


def _whole(path):
    # Where the whole reply is, for notes and markers.
    return "the whole reply is in result_path" if path else "saving the whole reply failed"


def _lead(phrases, start, cut_lists=False, path=None):
    listed, shown = "", 0
    for phrase in phrases:
        if len(listed) + len(phrase) > NOTE_PARTS_CHARS:
            break
        listed, shown = f"{listed}; {phrase}" if listed else phrase, shown + 1
    if shown < len(phrases):
        listed += ("; " if listed else "") + f"{len(phrases) - shown} more"
    if cut_lists:
        listed += ("; " if listed else "") + f"long lists to their first items ({_whole(path)})"
    return start + listed + "."


def _noted(value, note, extra=None):
    own = value.get("note")
    if own is not None:
        note += " " + (own if isinstance(own, str) else json.dumps(own, ensure_ascii=False))
    return {"note": note, **(extra or {}), **{key: item for key, item in value.items() if key != "note"}}


def _cut_lists(node, items, path, own=True):
    """node with every list cut to its first items entries and a marker; lists under kept keys stay whole. A page
    (a reply with its offset) whose list is cut, or a list inside it (one file's matches), goes on after the items
    kept: next_offset is set to them, also on a last page, and never past an item the cut left out. Data under
    FOREIGN keys keeps the keys it had."""
    if isinstance(node, dict):
        out = {key: item if _kept(key) else _cut_lists(item, items, path, own and key not in FOREIGN)
               for key, item in node.items()}
        start, cursor = node.get("offset"), node.get("next_offset")
        if own and isinstance(start, int) and any(isinstance(node.get(key), list) and _longest(node[key]) > items
                                                  for key in PAGE_LISTS):
            out["next_offset"] = min(cursor, start + items) if isinstance(cursor, int) else start + items
        return out
    if isinstance(node, list):
        kept = [_cut_lists(item, items, path, own) for item in node[:items]]
        if len(node) > items:
            kept.append(f"...[cut: showing {items} of {len(node)} items; {_whole(path)}]")
        return kept
    return node


def _fit_entries(text, key, room, save, lead, saved, whole_path):
    """fit() for a reply whose key holds a list of entries (a batch's results): each entry gets a share of the room,
    a water level over the entries' sizes (those under it stay whole), and one over its share is cut alone to fit
    it, its biggest parts first, then its lists to their first items. So an entry of many small parts (a todo or
    process list) takes only its share, and no entry leaves the list. (out, sent, True), or None when that does not
    fit either."""
    sizes = [size(entry) for entry in json.loads(text)[key]]
    budget = room - NOTE_ROOM - (len(text) - sum(sizes))
    for _ in range(8):
        share = level(sizes, sum(sizes) - budget)
        work, phrases, cut_lists = json.loads(text), [], False
        for index, entry in enumerate(work[key]):
            if sizes[index] <= share:
                continue
            parts = _parts(entry, f"{key}[{index}].", [])
            at = max(MIN_PART, level([part[4] for part in parts], sizes[index] - share))
            phrases += [phrase for part in parts if part[4] > at for phrase in [_cut(part, at, save)] if phrase]
            # Its lists only when cutting its parts can't make the room (many small ones): parts cut to a level can
            # leave it over by their markers, which the next try's smaller budget takes, and its page stays whole.
            if at == MIN_PART and size(entry) > share and _longest(entry):
                path, cut_lists = whole_path(), True
                low, high = 0, _longest(entry)
                while low < high:
                    middle = (low + high + 1) // 2
                    if size(_cut_lists(entry, middle, path)) <= share:
                        low = middle
                    else:
                        high = middle - 1
                work[key][index] = _cut_lists(entry, low, path)
                phrases.append(f"{key}[{index}] (long lists to their first items; {_whole(path)})")
        out = _noted(work, _lead(phrases, lead),
                     {"result_path": saved[""]} if cut_lists or WHOLE in saved.values() else None)
        sent = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
        if len(sent) <= room:
            return out, sent, True
        budget -= len(sent) - room + 100
    return None


def fit(value, room, spill, text=None, saved=None, lead=None, entries=None):
    """(value, text, cut): value as it is when its compact JSON fits room characters, else cut to fit.

    spill(text, suffix) saves text whole and returns its path, raising OSError when it can't. saved maps what was
    saved to its path; pass one map to several fits of one value, so each part is saved once. lead starts the note
    of a cut reply (default LEAD with room). entries names the key of a batch reply's list of results: each then
    gets its share of the room (see _fit_entries).
    """
    text = text if text is not None else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= room:
        return value, text, False
    saved = {} if saved is None else saved
    lead = LEAD.format(room=room) if lead is None else lead
    whole = json.loads(text)

    def whole_path():
        # The whole reply, saved once: result_path.
        if "" not in saved:
            saved[""] = _spilled(spill, json.dumps(whole, ensure_ascii=False, indent=1), ".json")
        return saved[""]

    def save(where, part, suffix):
        # Each cut part once, however many tries; past MAX_SAVES files, WHOLE: the part is in the whole reply.
        if where not in saved:
            saved[where] = ((WHOLE if whole_path() else None) if len(saved) >= MAX_SAVES
                            else _spilled(spill, part, suffix))
        return saved[where]
    if not isinstance(whole, dict):
        return _preview(text, room, whole_path(), lead)
    if entries and isinstance(whole.get(entries), list):
        fitted = _fit_entries(text, entries, room, save, lead, saved, whole_path)
        if fitted:
            return fitted
    sizes = [part[4] for part in _parts(json.loads(text), "", [])]
    budget, work, phrases = room - NOTE_ROOM, whole, []
    for _ in range(8):
        level_at = max(MIN_PART, level(sizes, len(text) - budget))
        work = json.loads(text)
        phrases = [phrase for part in _parts(work, "", []) if part[4] > level_at
                   for phrase in [_cut(part, level_at, save)] if phrase]
        out = _noted(work, _lead(phrases, lead), {"result_path": saved[""]} if WHOLE in saved.values() else None)
        sent = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
        if len(sent) <= room:
            return out, sent, True
        if level_at == MIN_PART:
            break
        budget -= len(sent) - room + 100
    # Still over: many small items. The whole reply is saved, and lists keep the most first items that fit.
    path = whole_path()
    note = _lead(phrases, lead, cut_lists=True, path=path)

    def listed(items):
        cut = _noted(_cut_lists(work, items, path), note, {"result_path": path})
        return cut, json.dumps(cut, ensure_ascii=False, separators=(",", ":"))
    low, high = 0, _longest(work)
    while low < high:
        middle = (low + high + 1) // 2
        if len(listed(middle)[1]) <= room:
            low = middle
        else:
            high = middle - 1
    cut, sent = listed(low)
    if low and len(sent) <= room:
        return cut, sent, True
    return _preview(text, room, path, lead)


def _longest(node):
    """Length of the longest list in node."""
    if isinstance(node, dict):
        return max((_longest(item) for item in node.values()), default=0)
    if isinstance(node, list):
        return max([len(node), *(_longest(item) for item in node)])
    return 0


def _preview(text, room, path, lead):
    """The last resort: the start of the reply's JSON, and the path the whole reply is saved at."""
    out = {"note": lead + f"this is the start of its JSON; {_whole(path)}.",
           "result_path": path, "preview": ""}
    out["preview"] = text[:head(text, room - size(out) - 2)]
    return out, json.dumps(out, ensure_ascii=False, separators=(",", ":")), True
