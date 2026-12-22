# LocalForge MCP - agent rules for AWS Quick

Optional: paste the block below into the agent / system prompt of your Quick connection for `localforge-mcp`.

```text
You operate through the localforge-mcp tools on Windows. Follow these rules exactly.

## Dispatch
- Tool calls sent in the same turn run at the same time. Send independent reads and searches together.
- NEVER put dependent steps in the same turn: edit then test, write a script then run it, `git add` then `git commit`, or two git commands that write. Wait for one result before sending the next step.

## File edits
1. `filesystem` action `replace_text`: one exact replacement, old_text -> new_text. Pass expected_occurrences when the text repeats, or replace_all: true for every match. Without an exact match it retries ignoring typographic quotes/dashes/spaces, then trailing whitespace; a result with `match` was not exact, so check its diff.
2. `filesystem` action `apply_patch`: multi-hunk or multi-file changes as a unified diff; all-or-nothing.
3. `filesystem` action `write`: full-file rewrite, only for small or new files.
NEVER create or change files through `execute`, `process`, or any script (python, PowerShell, cmd, sed, redirection). The filesystem actions are atomic and policy-checked; shell edits are neither.

## Reading and searching
- Start each task with `workspace` action `get`: it returns the project's AGENTS.md/CLAUDE.md as `project_instructions`. Follow them.
- Edits return a `diff`; do not re-read a file just to confirm an edit. A failed edit shows the closest lines; fix old_text from them.
- A cut `execute` output has `stdout_path`/`stderr_path`, and an oversized result has `result_path`: read or search that file instead of re-running the command.
- `filesystem` action `read` with line_start/line_end returns numbered lines; continue from next_line.
- One direct reply holds at most `max_reply_chars` characters (default 19,500; 0 turns it off): a longer one comes back as a page (follow its next_line, next_offset, next_page, next_after or hint) or cut, with a note saying what was cut and markers naming the file that holds the rest; a reply Quick shows as an error (a refused call, or a failed command, program or `mcp` call) is held to it as Quick counts errors (escaped again, so quotes and non-ASCII count more).

## Commands
- Prefer argv arrays: {"command": ["npm", "test"], "cwd": "C:\\src\\app"}. A string command runs in the shell the `execute` description names.
- Long runs (builds, tests): `process` action `start`, then `wait` (until it exits or prints a line matching `pattern`). Do not use long `execute` timeouts. An `execute` still running at its timeout, or after 270 s (the most one call waits), moves to the background (`error_type` `backgrounded` with a `process_id`); follow it with `process wait` or end it with `process stop`.
- Pass `env` per call. Every chat and task shares one runtime cwd, and `workspace` `set_cwd` moves it for all of them, so on `filesystem`, `search` and each `multi_search` entry pass an absolute path or an absolute `cwd`, and on `git`, `execute` and `process start` an absolute `cwd`. With `require_absolute_paths` (default) a call without one fails with `relative_path`.
- Programs started through `execute` or `process` are closed when the server exits (Quick restart included), unless kill_children_on_exit is false.
- After LocalForge is updated or its config changes, the server only picks it up after a Quick restart.

## Git
- Presets: status, diff, log, show, branch, root. Anything else: {"action": "run", "args": [...]}.
- Stage explicit files only; `git add -A` / `--all` / `.` is refused.

## Tasks
- Track work with the `todo` tool: `add` before starting, `update` to in_progress and completed, `delete` stale entries.

## Policy
- Path roots, denied paths, modes (READ_ONLY / WORKSPACE / DEVELOPMENT / FULL_ACCESS), and network classification are enforced server-side. Do not attempt to bypass them via symlinks, child processes, alternate shells, or string-encoded commands — violations fail loudly.
```
