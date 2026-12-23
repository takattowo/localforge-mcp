# LocalForge MCP

Local Windows coding runtime for AWS Quick and other MCP clients. It gives an agent a real workspace: files, code search, Git, foreground commands, and long-running processes, run on the host under your own Windows account. Policy checks (modes, roots, denied paths, environment filtering) apply before the tools touch anything; it is not an OS sandbox and does not hide projects in a virtual filesystem.

> Beta software with powerful host access. Read [Safety notes](#safety-notes) and [`SECURITY.md`](SECURITY.md) before use.

## Requirements

- Windows 10 or 11 (POSIX works for most tools; see [Limitations](#limitations)).
- Python 3.11 or newer, preferably from python.org (not the Microsoft Store; see [Limitations](#limitations)).
- Git, for the `git` tool.
- ripgrep (optional, recommended): faster `search`; a Python fallback is used without it. On Windows, the `rg.exe` that AWS Quick ships counts when none is on `PATH`.
- PowerShell 7 (optional, recommended): `&&`/`||` anywhere in string commands (Windows PowerShell 5.1 gets the usual cases rewritten). `winget install --id Microsoft.PowerShell --source winget`.
- Whatever your projects need (Node.js, .NET SDK, Java, Docker, ...).

## Install

```powershell
cd C:\path\to\localforge-mcp
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e .
Copy-Item localforge.example.json localforge.json
notepad localforge.json
```

Optional: `.\.venv\Scripts\python.exe -m pip install -e ".[images]"` adds Pillow, so `filesystem` `read` returns a shrunken copy of an image over 1.5 MB instead of failing (see [`filesystem`](#filesystem)). The server starts without it.

Optional: `.\.venv\Scripts\python.exe -m pip install -e ".[pdf]"` adds pypdf and cryptography, so `filesystem` `read` returns the text of PDF files, AES-encrypted ones too (see [`filesystem`](#filesystem)); .docx and .pptx need nothing.

Optional: `.\.venv\Scripts\python.exe -m pip install -e ".[lsp]"` adds basedpyright, the Python language server behind [`lsp`](#lsp); LocalForge looks in its own venv's `Scripts` folder before `PATH`, so nothing else is needed for Python. TypeScript and JavaScript need `npm i -g typescript-language-server` plus a TypeScript 5 `tsserver.js`: the project's `node_modules`, or `lsp_tsserver` (the global TypeScript 7 has none). Without a server, edits and reads work as before, plus one `lsp: {status: unavailable, reason}` block per language and root.

Set `workspace_root`, `allowed_read_roots` and `allowed_write_roots` (see [Config](#config)). `localforge.json` is gitignored.

## Add to Quick

Create a **Local** MCP connection:

- Name: `LocalForge MCP` (ID `localforge-mcp`)
- Command: `C:\path\to\localforge-mcp\.venv\Scripts\python.exe`
- Arguments: `-m agent_runtime.server`
- Environment: `LOCALFORGE_CONFIG=C:\path\to\localforge-mcp\localforge.json`
- Startup timeout: `60` seconds

Toggle the connection off and on (or restart Quick) after changing the config: it is read once at startup. Other MCP clients use the same command, arguments and environment (transport is stdio, protocol `2025-06-18`). [`QUICK.md`](QUICK.md) has optional agent rules to paste into the connection's prompt.

Without `LOCALFORGE_CONFIG` the server tries the older `WIN_AGENT_RUNTIME_CONFIG`, then `localforge.json` in its working directory, then `localforge.json` next to the server (the repo folder), so the variable is optional when the config sits there.

Smoke test: run the same command in a terminal with `$env:LOCALFORGE_CONFIG` set. A blank terminal means it is waiting for newline-delimited JSON-RPC on stdin; `Ctrl+C` stops it.

## Remote access (HTTP)

For a cloud MCP client (such as a Quick **Model Context Protocol** connector, which reaches the server from the web and from schedules without the desktop app), serve MCP Streamable HTTP instead of stdio:

```powershell
.\.venv\Scripts\python.exe -m agent_runtime.server --http 8765
```

It listens on `127.0.0.1:8765` only (`--http 0` picks a free port and prints it) and answers POST at `/mcp/<http_token>`: other paths get 404, GET and DELETE there get 405, and other methods 501. Set `http_token` in `localforge.json` to a long random string (16 or more letters, digits, `-` or `_`; without one `--http` refuses to start), for example `[guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')`. The token sits in the URL because Quick's connector sends no custom headers: anyone with the URL has full use of the server, so keep it secret. Replies are plain JSON (no SSE stream, no sessions, so no `log_to_client` or progress notifications).

To reach it from the internet, put an HTTPS tunnel in front, e.g. Tailscale Funnel (`tailscale funnel --bg 8765`, from an Administrator console), and use `https://<machine>.<tailnet>.ts.net/mcp/<http_token>` as the MCP server endpoint with **No authentication**. Pick a tunnel that keeps a request open for the longest call you run: Quick allows 5 minutes per call, while Cloudflare cuts requests at about 2 minutes. The HTTP server is a separate process from the stdio one Quick desktop starts: its processes and kept `program` values are its own, while the todo list (in the state file) is shared, and each `todo` call re-reads it. Calls share the `max_concurrency` workers as on stdio; past 128 waiting requests the server answers 503. To change the token, stop the old server first: a second server on the same port refuses to start.

## Config

One repository:

```json
{
  "workspace_root": "C:\\src\\my-app",
  "mode": "DEVELOPMENT",
  "allowed_read_roots": ["C:\\src\\my-app"],
  "allowed_write_roots": ["C:\\src\\my-app"],
  "denied_paths": ["C:\\src\\my-app\\.git\\hooks", "%USERPROFILE%\\.ssh"]
}
```

Several repositories under one parent: use `C:\src` for `workspace_root` and both root lists. `localforge.example.json` lists the other common keys with their defaults. An unknown key fails at startup with `unknown config key: X`. Paths in roots and `denied_paths` expand `~` and `%VAR%`; relative ones resolve against `workspace_root`; roots must exist.

### Modes and paths

| Key | Default | Meaning |
|---|---|---|
| `workspace_root` | required | Starting cwd; base for relative paths. |
| `mode` | `DEVELOPMENT` | `READ_ONLY` (read, list, stat, checkpoints only), `WORKSPACE` (file changes, no process execution), `DEVELOPMENT` (files and processes), `FULL_ACCESS` (dedicated tools may leave the roots; `denied_paths` still apply). |
| `allowed_read_roots` | `[workspace_root]` | Where the dedicated tools may read. |
| `allowed_write_roots` | `[workspace_root]` | Where they may write. |
| `denied_paths` | `[]` | Always refused, in every mode (`path_denied`). |
| `network` | `unrestricted` | `disabled` blocks recognised network commands (`network_denied`). |
| `state_file` | `.localforge-state.json` next to the config | Persists the `todo` list. |

### Commands and environment

| Key | Default | Meaning |
|---|---|---|
| `default_shell` | `auto` | Shell for string commands: `auto`, `pwsh`, `powershell`, `cmd`, `sh`. |
| `allow_shell_commands` | `true` | `false` refuses string commands and argv arrays with `shell: true` (`shell_denied`); other argv arrays still run. |
| `default_timeout_seconds` | `600` | Timeout of `kill_on_timeout` calls and `git` commands (one call still waits at most 270 s, see `execute`); a longer explicit `timeout` gets a `warning`. |
| `execute_background_after_seconds` | `120` | Foreground wait of an `execute` without `timeout`; also the time budget of a sequential `batch`. |
| `idle_timeout_seconds` | `0` | Default `idle_timeout` of `execute` and `process start`: stop a command that prints nothing for this many seconds (0 to 86400; `0` is off). The `git` tool and `edit_checks` don't use it. |
| `max_processes` | `50` | Processes running or still holding output. |
| `process_ttl_seconds` | `3600` | An exited process stays listed and readable for this long after it ends (exits with its output closed). |
| `kill_children_on_exit` | `true` | Put children in a kill-on-close Windows job, so they end when the server does. |
| `inherit_environment` | `PATH`, `PATHEXT`, `SYSTEMROOT`, `WINDIR`, `TEMP`, `TMP`, `COMSPEC`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, `ProgramFiles`, `ProgramFiles(x86)`, `ProgramData`, `SystemDrive`, `USERNAME`, `USERDOMAIN`, `COMPUTERNAME`, `PROCESSOR_ARCHITECTURE`, `NUMBER_OF_PROCESSORS`, `ProgramW6432`, `CommonProgramFiles`, `CommonProgramFiles(x86)`, `CommonProgramW6432`, `ALLUSERSPROFILE`, `PUBLIC`, `HOMEDRIVE`, `HOMEPATH`, `OS`, `PSModulePath`, `PROCESSOR_IDENTIFIER`, `PROCESSOR_LEVEL`, `PROCESSOR_REVISION` | Variables children inherit, when LocalForge's own environment has them: one it lacks (Quick may start it without some user variables, such as `JAVA_HOME`) goes in `extra_environment`. A list of your own replaces this one, so keep `SystemDrive` and `ProgramData` (ssh needs it). |
| `deny_environment` | `*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*KEY*`, `AWS_*`, `AZURE_*`, `GITHUB_*`, `NPM_TOKEN` | Name globs never passed on; a call's `env` naming one fails with `environment_denied`. |
| `extra_environment` | `{}` | Variables added for every child. |

`default_shell: "auto"` picks `pwsh` when PowerShell 7 is installed (on Windows also found in its MSI or Store/winget folder when not on `PATH`), else `powershell` (Windows PowerShell 5.1) on Windows and `sh` elsewhere. It is resolved once at startup; restart after installing PowerShell 7. Under `pwsh`, shell commands get `NO_COLOR=1`. Windows PowerShell 5.1 has no `&&`/`||`, so under `powershell` they are rewritten the way PowerShell 7 defines them: `a && b || c` runs as `a; if ($?) { b }; if (-not $?) { c }`. A chain inside `( )`, `[ ]` or `@{ }`, one after an assignment (`$x = a && b`), or anything the rewrite is unsure of runs as written, as before (a failed one gets a `hint`). In 5.1, `$?` is false after a native command with `2>&1` that writes to stderr, even when it succeeds. Under `powershell`, a command that mentions `curl` or `wget` drops those aliases so the real `curl.exe` runs.

`network: "disabled"` is command classification, not packet filtering: it blocks `curl`, `wget`, `git`, `npm`, `npx`, `pnpm`, `yarn`, `pip`, `python`, `py` and `docker` with `install`, `fetch`, `pull`, `push`, `clone` or a URL, and nearly every `gh` command. Use Windows Firewall, a proxy, a container or a VM for real restrictions.

### Limits and output

| Key | Default | Meaning |
|---|---|---|
| `max_file_read_bytes` | `1000000` | Byte-read cap; `replace_text`/`multi_edit` refuse bigger files (`file_too_large`). |
| `read_outline_bytes` | `18000` | A plain `read` (no `line_start`/`line_end`, non-zero `offset`, `max_bytes`, `pages`, `max_chars` or `full`) of a text file over this many bytes returns its outline and first lines instead of the whole file; `0` turns that off. Quick cuts a reply over about 20,000 characters to a preview, so the default usually keeps a plain read under it (JSON escaping can make a reply longer than the file's bytes). An integer, 0 or more. |
| `max_read_chars` | `60000` | Line-mode `read` budget, which also caps the first lines of an outline read (minimum 64). |
| `max_inline_output_bytes` | `30000` | Per-stream `execute` output in the reply; default `process read` page. |
| `max_capture_bytes` | `1000000` | Output saved to the log file when cut. |
| `process_buffer_bytes` | `4000000` | Kept output per process; the oldest part is dropped past it. |
| `max_result_bytes` | `200000` | The relay limit in bytes: a reply, an error reply too, is held to it as well as to `max_reply_chars`; with that off, any tool result above this is saved to a file, and an error reply above it has its message cut and saved whole (minimum 1024; while `max_reply_chars` is on, at least 8000, as a character can take 4 bytes: raise it, or set `max_reply_chars` `0`). |
| `max_reply_chars` | `19500` | Most characters a direct `tools/call` reply takes, counted on its compact JSON as sent (Quick shows a text block whole up to 20,000 characters, else a 1,000-character preview), and a reply Quick shows as an error as Quick counts it. A longer reply comes back as the tool's own page or is cut to fit, see [Large results](#large-results); the calls a `batch` or `program` makes get whole results. `0` turns it off; else at least 2000. |
| `spill_dir` | per-config folder under `%TEMP%\localforge-results` | Where saved output goes; added to the read roots. |
| `max_concurrency` | `16` | Tool calls run in parallel; a running `program` holds one for its whole run. |
| `program_timeout_seconds` | `120` | Time limit of a `program` without `timeout_seconds`. |
| `program_max_timeout_seconds` | `280` | Most a `program` may ask for with `timeout_seconds`. Quick ends a tool call at 300 s, so keep it under that. |
| `program_max_calls` | `5000` | `lf.*` calls per `program` (a `batch` counts as one). |
| `repo_map_time_budget_seconds` | `20` | Time limit of one `workspace` `map` call, listing the files included: the scan stops at 75% of it, and a map cut short says so in `notes`. |
| `repo_map_max_files` | `20000` | Files one map scans (past it, `notes` names the file cap). |
| `repo_map_max_file_bytes` | `1000000` | Bigger files are left out of the map. |
| `repo_map_cache_files` | `50000` | Parsed files the map keeps in memory, server-wide, by path, modification time and size; emptied once past it. `0` keeps none. |
| `edit_diff_max_bytes` | `4000` | Diff returned by edits; `0` turns it off. |
| `edit_checks` | `{}` | File glob to argv run after each edit of a matching file. Any nonzero exit fails the check: the no-match exit codes `execute` counts as success don't apply. |
| `edit_check_timeout_seconds` | `30` | Timeout of an edit check, at most 270 s (one call's wait). The checks of one call (an `apply_patch`'s files, a batch's edits) share its 280 s: a check is stopped when that is used (with a `note`), and one with under 1 s left is not run (`ok: false`, `error`). |
| `checkpoints` | `true` | Back up each file before LocalForge changes it, for `filesystem` `undo` and `restore`; `false` turns it off. See [Checkpoints](#checkpoints). |
| `checkpoint_dir` | `%LOCALAPPDATA%\LocalForge\checkpoints` on Windows, else `~/.localforge/checkpoints` | Where the backups are kept, outside the repos. One LocalForge process uses a folder at a time; one that can't be used turns checkpoints off (a stderr line), not the server. With a Microsoft Store Python (or a venv made from it), Windows redirects writes under `%LOCALAPPDATA%` to the package's own `LocalCache` folder, so the backups don't show at the default path in Explorer: set `checkpoint_dir` to see them there. |
| `checkpoint_days` | `7` | Backups older than this are dropped, a whole call at a time. |
| `checkpoint_max_bytes` | `1000000000` | Past this total the oldest calls' backups are dropped; a call over it on its own goes first, alone. At least `checkpoint_max_file_bytes`. |
| `checkpoint_max_file_bytes` | `20000000` | A bigger file is changed without a backup (`checkpoint_skipped: "too_large"`). |
| `load_project_instructions` | `true` | `false`: `workspace` reads no instruction files. |
| `project_instruction_files` | `["AGENTS.md", "CLAUDE.md"]` | Instruction file names. |
| `max_project_instruction_bytes` | `8000` | Total budget for them. |
| `log_to_client` | `false` | MCP log notification per tool call (`LOCALFORGE_LOG=1` writes it to stderr). |
| `call_log` | off | File that gets one JSON line per tool call: `at` (UTC), `client` (the name from `initialize`), `tool`, `action` (only for a tool called with a string `action`: filesystem, git, process, workspace, todo, mcp, lsp), `server` (for `mcp` calls that name a `server`: the server name, or `other` when it isn't a short identifier), `git_command` (only for `git` with action `run`: the first argument, e.g. `commit`, if it doesn't start with `-`), `progress` (`true`, only when the `tools/call` request carried a `progressToken`; not on the calls inside a `batch` or `program`), `nested` (`true` for a call made inside a `batch` or `program`), `image` (`true` when a direct call's reply carried an image), `outline` (`true` when a `read` returned the outline reply), `full` (`true` when the call passed `full: true`, as a boolean or a string), `result` (`ok`, `failed` for a result with `success: false` or a `program` with `ok: false`, or the error code), `ms` and `chars` (result size), and `cut` (`true`) with `sent` (the characters sent) when what a direct call sent differs from the tool's whole reply: the reply cap cut it or, with the cap off, the `max_result_bytes` preview replaced it; results only, so a call whose `result` is an error code has neither, as it has no `chars`. Never any other argument (no paths, commands or contents); `action`, `server` and `git_command` are logged only as plain identifiers (letters, digits, `_`, `-`, at most 32 characters), else as `other`. A relative path is next to the config; environment variables expand: `${NAME}` and `%NAME%` must be set (an unset one is a config error), a bare `$NAME` expands if set and otherwise stays as written, as do `$$`, `%%` and a lone `$` or `%` (`\\nas\d$`). A `batch` or `program` logs each call inside it, then itself. Keys come in this order, absent ones skipped: `at`, `client`, `tool`, `action`, `git_command` or `server`, `progress`, `nested`, `image`, `outline`, `full`, `result`, `ms`, `chars`, `cut`, `sent`, `error`. Summing `chars` over the lines without `nested` gives what reached the model, since a `batch` line already includes its calls' results and a `program` line its return value, with these exceptions: the `chars` of an `image` line count the image data, which goes out as an image block; a result over `max_result_bytes` reaches the model as a preview of a saved file; a reply the reply cap cut reaches it as `sent` characters; and a call whose `result` is an error code has no `chars`, though its error reaches the model. A file that can't be written turns the log off until restart, with one stderr line; calls are never failed for it. Servers sharing one file (two clients' LocalForge) can rarely lose or break a line written at the same instant, so readers should skip lines that don't parse. |
| `call_log_errors` | `false` | With `call_log`, a call that doesn't end `ok` also gets `error`: the first 200 characters of what went wrong, on one line. A refused call logs its message, a failed command its `error_type`, exit code and stderr (else stdout), a failed `program` its error's `kind: message`, a failed `mcp` `call` the tool's error text (else its data, else `an error result with no text`), or its `error_type` and message when it got no result, an unexpected server error its exception. Unlike the rest of the line it can hold paths, command output and secrets, so it is off by default. |
| `progress_interval_seconds` | `10` | On stdio, a `tools/call` request whose `params._meta` carries a `progressToken` gets a `notifications/progress` every this many seconds while it runs, once accepted (so also while it waits for a free worker): `progress` is the seconds elapsed (always increasing), `message` reads `running 20 s`. The token is a string or a finite number. They stop before the reply is written, when the call fails, or once it is cancelled; a request without a token gets none, as MCP requires, and so do the calls inside a `batch` or `program`. `0` sends none; otherwise 0.05 to 86400. HTTP mode never sends them: its replies are plain JSON with no stream. |
| `structured_content` | `false` | Add `structuredContent` to tool results. |
| `advanced_features` | `false` | See [Advanced features](#advanced-features). |
| `require_absolute_paths` | `true` | Every call names its location: `filesystem` and `search` (and each `multi_search` entry) an absolute `path`/`destination` or an absolute `cwd`; `git`, `execute` and `process start` an absolute `cwd`; `workspace` `set_cwd` and `map` an absolute `path`. Otherwise `relative_path`, since the runtime cwd is shared by every chat and task of the client. Search hits are then absolute. `false` lets calls use the runtime cwd. |
| `http_token` | `""` | Secret path for `--http`: MCP is served at `/mcp/<http_token>` only. 16 or more letters, digits, `-` or `_`; required with `--http`. See [Remote access](#remote-access-http). |
| `mcp_hub` | `true` | `false` turns the `mcp` tool off (not listed). See [MCP hub](#mcp-hub). |
| `mcp_servers_file` | `localforge.mcp.json` | The hub's servers file; a relative path is relative to this config's folder. |
| `lsp` | `true` | Language servers: the [`lsp`](#lsp) tool, new errors on edit results, a warm-up on reads. A server starts only when its program is found, and stops when idle; `false` (or mode `READ_ONLY`/`WORKSPACE`, which run no programs) turns it all off and the tool is not listed. |
| `lsp_languages` | `["python", "typescript"]` | Which servers may run; `csharp` (csharp-ls) also needs `lsp_opt_in`. |
| `lsp_overrides` | `{}` | Language to server program, e.g. `{"python": "C:/venv/Scripts/basedpyright-langserver.exe"}`; else LocalForge's own `Scripts` folder, then `PATH`. |
| `lsp_tsserver` | `null` | A TypeScript 5 `tsserver.js` for projects with none in `node_modules`. |
| `lsp_opt_in` | `{}` | `{"csharp": [repo folders]}`: csharp-ls runs `dotnet restore` and MSBuild, so it runs only there, and only with `csharp` in `lsp_languages` too. |
| `lsp_idle_timeout` | `{}` | Language to seconds idle before its server stops (defaults: python 600, typescript and csharp 300). |
| `lsp_edit_wait` | `{}` | Language to seconds an edit check waits for fresh diagnostics, twice over at most (defaults: python 3, typescript and csharp 2; at most 15). |
| `lsp_max_open` | `200` | Files open per server; the least recently used close first. |
| `lsp_check_edits` | `true` | `false`: edits carry no `lsp` block and never start a server (the servers still hear of them). |

`edit_checks` example (keep checks as argv arrays: wrapping one in `cmd /c` or `powershell -Command` lets a crafted file name inject shell syntax):

```json
"edit_checks": {
  "*.py": ["python", "-m", "py_compile", "{path}"],
  "*.js": ["node", "--check", "{path}"]
}
```

The first matching glob wins and `{path}` becomes the edited file. The result carries `check` (`{"ok": true}` or the failing command, exit code and output); a failing check does not undo the edit. Checks need a mode that runs processes.

## Tools

Argument names are forgiving (`old`/`find` for `old_text`, `new`/`replacement` for `new_text`, `text` for `content`, `file`/`target` for `path`, `start`/`end` for `line_start`/`line_end`, `dest` for `destination`, `pattern` for `query`, `cmd` for `command`, `id` for `process_id`, `dir` for the `workspace` path); a canonical name wins. Values are fixed to the schema type when unambiguous (`"true"`, `"42"`, a bare string for a list, a JSON string for an array or object, whose strings may hold raw line breaks); anything else fails with one `invalid_arguments` listing every bad argument (an array or object sent as a JSON string that doesn't parse says why).

In `tools/list`, `search` and `multi_search` carry `annotations: {"readOnlyHint": true}`: they change nothing, so a host may ask less before running them.

### `workspace`

- `get`: workspace root, cwd, Git root, and `project_instructions`: the instruction files in every folder from the Git root (or `workspace_root`) down to the cwd, outermost first, within `max_project_instruction_bytes` (a file past it is listed as `{"path", "skipped": "budget"}`). In a Git repo also `branch` (`(detached at <sha>)` on a detached HEAD), `dirty` (`git status --porcelain` lines, at most 50; `dirty_truncated` and `dirty_count` when cut) and `recent_commits` (the last 5 as `<sha> <subject>`); a field whose git call fails or takes over 5 s is left out. Git state needs a mode that allows running git (`DEVELOPMENT`, `FULL_ACCESS`); `READ_ONLY` and `WORKSPACE` leave it out, since `git status` runs programs named in `.git/config`. Call it once at the start of a task.
- `set_cwd`: change the cwd inside the read roots; returns the same fields. `path` is absolute while `require_absolute_paths` is on (default), relative to the cwd only when it is off. Use it to switch projects; for a one-off command pass `cwd` instead. `cd` inside a command does not carry over. In `batch` it needs `sequential: true`. The cwd is shared by every chat and task, so with `require_absolute_paths` (default) only `workspace` itself uses it: every other call passes an absolute `cwd` or absolute paths.
- `map`: a ranked outline of the folder at `path` (absolute, inside the read roots; the cwd if left out while `require_absolute_paths` is off; the cwd never moves): the files other code depends on most, each with its key classes and functions and their line numbers (`12│    def f():`), fitted to `budget_tokens` (an integer, default 1000, 100 to 8000, about 4 characters a token). Use it first in an unfamiliar repo. `focus` (a path, or a list of paths or names) ranks those first: pass an entry point such as `Program.cs` there, since few files refer to it. Python is read with `ast`; TypeScript/JavaScript, C#, Go, Rust, Java/Kotlin, PowerShell, GDScript, C/C++, Ruby, PHP and Swift by line patterns, with known gaps (C# properties, events and delegates; Java package-private and C# members without a modifier; Rust and TS `const`; JS closures shown as top-level names). The reply has `text`, `files` (path and score, best first), `files_scanned`, `files_total`, `files_parsed`, `symbols_total`, `truncated`, `notes`, `elapsed_ms` and `root`. `notes` say what was left out and why (time budget, file cap, big files, Python read by patterns, folders never scanned, vendored files, files the read policy refuses or reached through a link, untracked folders that may be listed in part (file cap or time limit), a folder git ignores, listing the files using up the time budget). `truncated` is true when the budget, the time limit or the file cap cut the map, and `text` then ends with `… +N files and M symbols not shown (budget)`. Files come from one `git ls-files` call (tracked and untracked, not ignored; an untracked folder is walked with links pruned, so a junction loop in it is not followed, up to `repo_map_max_files` names in all, tracked files included, or half the time budget from the start of the call, else with a note; a nested repository in an untracked folder, at any depth (the folder itself included), is left out) in modes that run git, else a walk; links to folders are not followed in either mode; `.git`, `node_modules`, virtualenvs, `bin`/`obj`, vendored and minified files are left out. A call stays within `repo_map_time_budget_seconds`; on a huge repo pass a subfolder. Maps of one repo run one at a time; all maps share one cache of parsed files (`repo_map_cache_files`).

### `filesystem`

Actions: `read`, `list`, `stat`, `write`, `replace_text`, `apply_patch`, `mkdir`, `delete`, `move`, `copy`, `checkpoints`, `restore`, `undo` (and `multi_edit`, see [Advanced features](#advanced-features)).

`path` and `destination` are absolute, or relative to the call's `cwd` argument (an absolute folder). Without `cwd` they use the runtime cwd, which `require_absolute_paths` (default) refuses.

- `read`: a plain read of a text file over `read_outline_bytes` is an outline read (next bullet); other plain reads are byte mode (`offset`, `max_bytes`). Pass `line_start`/`line_end` for line mode: numbered `N<TAB>line` text, up to 2000 lines or `max_read_chars`, each line cut to 2000 characters (`...[line cut: N chars]`); continue from `next_line`; `total_lines` when the read reaches the end. A negative `line_start` (`-50`) reads the last lines; one past the end returns the last lines with a `note`. `read` on a directory lists it, with a `note`. An image (PNG, JPEG, GIF or WebP, told by its first bytes) comes back in either mode as an MCP `image` content block after the text, which holds `path`, `mime_type` and `size`. The limit is 1.5 MB (1,500,000 bytes, separate from `max_file_read_bytes`), since Quick's device relay dropped a 1.95 MB image; a bigger one comes back shrunk with the `images` extra (below), else fails with `image_too_large`. `batch` and `program` results leave the image out, with a `note`; they don't read, shrink or encode it, so they return `path`, `mime_type` and `size` for an image of any size.
  - Outline reads: a plain `read` of a text file over `read_outline_bytes` (default 18000; 0 turns it off), meaning no `line_start`/`line_end`, non-zero `offset`, `max_bytes`, `pages`, `max_chars` or `full: true`, returns `path`, `size`, `total_lines`, `outline`, `content`, `line_start` 1, `line_end`, `truncated`, `next_line` (when lines remain) and a `note`, under 12,000 characters of JSON for any file, instead of up to `max_file_read_bytes` of text. `truncated` is true when lines were left out (`next_line` is then where to go on) or a shown line was cut (`...[line cut]`: the rest of that line needs `full: true`); `total_lines` is `null` for a file too big to count quickly (`truncated` is then true, and a negative `line_start` reads its last lines). `outline` (absent when the file has none) lists the definitions of a file `workspace map` parses (Python exactly, other languages by line patterns), one per line as `12│def f():` (nested defs indented 4 spaces per depth), or the `#` headings of a Markdown file outside code fences and front matter, cut near 6,000 characters with a last line saying how many more there are; other file types, files over `repo_map_max_file_bytes` and minified files (very long lines on average) have none. `content` holds the first lines numbered as in line mode (about 3,000 characters with an outline, 6,000 without, never over `max_read_chars`, at most 200 lines). The `note` gives the size and line count and how to go on: `line_start`/`line_end` (from `next_line`), or `full: true` for the file in byte mode (up to `max_file_read_bytes`), as `read` answered before; the outline's last line, `… +N more`, points to `lsp` `symbols` or `search` for the rest. Calls inside a `batch` an agent makes are outlined too; a read a `program` makes (also through `lf.batch`) never is, as its text never reaches the model. An outline read still counts as a read for `changed_since_read` and prefetches for `lsp`. Folders, images and documents answer as before; a binary file is refused when its first 8 KB hold a NUL and `encoding` isn't UTF-16 or UTF-32, as in line mode.
  - Shrinking (with Pillow): the first frame, turned upright by its EXIF orientation, high-bit-depth images (16-bit) scaled to 8 bits, re-encoded as JPEG (quality 85), or PNG when it has transparency, and scaled down by 0.75 at a time (up to 6 tries) until it fits; the file is never changed. The text then holds `size` of the file on disk, `mime_type` of the image returned, `resized: {"original": {width, height, bytes}, "returned": {...}}` and a `note`. Without Pillow, or when it can't decode or shrink the file enough, it fails with `image_too_large`, as before, and the message says why.
  - Documents: a PDF, Word (.docx, .docm, .dotx, .dotm) or PowerPoint (.pptx, .pptm, .potx, .potm, .ppsx, .ppsm) file, told by its content (a text file that starts with `%PDF-` is taken for a PDF), comes back as text instead of the binary refusal, each page after a `--- page N ---` line (`--- slide N ---` for pptx). `pages` picks them: `"3"`, `"1-5"`, `"2,4,7-9"` or `"5-"` (page 5 on), at most 20 per call, default `"1-"`. A range whose end passes the last page is clamped (`"1-20"` means up to 20); numbers wholly past the end are left out with a `note`. The result has `content`, `format`, `pages`, `pages_total`, `size` and `truncated`, which means more remains: continue with `pages: "<next_page>-"`, or, when one page was longer than the limit, with `pages: <next_page>` and `offset: <next_offset>` (characters into that page). The limit is `max_read_chars`, at least 100 for documents, lowered by `max_chars` and, in a direct call, to what fits `max_reply_chars` (with a `note`) (under 100, 0 too, gives `invalid_arguments`). A call stops between pages after 10 s, with `next_page` and a `note` naming the selected pages left. `line_start`/`line_end` are refused for documents, and `pages`/`max_chars` for other files (`invalid_arguments`).
  - Docx keeps headings, lists, tables, text boxes, equations, tracked insertions (not deletions), footnotes and endnotes, and puts header and footer text before page 1 (each distinct text once, at most 6 lines of up to 300 characters plus a count line for the rest; field results such as page numbers left out; at most 24 distinct header and footer parts are read, and a `note` says when more were left out). Its pages split where Word's saved layout breaks them, and at page and section breaks; a docx from another editor splits only at explicit breaks. Pptx keeps titles, text top to bottom, tables, SmartArt text, chart titles and speaker notes, and marks hidden slides. A page with no text, or a part that can't be read (a header or footer on page 1, footnotes on the last page, a slide's chart, SmartArt or speaker notes), gets a `note`.
  - PDF needs the `pdf` extra (else `missing_extra`). There is no OCR: a scanned page comes back with a `note` ("no text layer"). A PDF over 200 MB is refused, as are password-protected and legacy (OLE) Office files, with advice (`unsupported`; for a spreadsheet, to export it as PDF); a damaged file gives `corrupt`, a PDF with a user password `encrypted`.
- `list`: paginated (`limit` default 200, max 1000; `offset`, with `next_offset` while entries remain), with `glob` and `include_hidden`.
- `write`: atomic full replacement; `mkdir` with `recursive` creates parents.
- `replace_text`: exactly `expected_occurrences` (default 1) matches of `old_text`, or every match with `replace_all: true` (at least one, exact only; with `expected_occurrences` as well, exactly that many exact matches). With no exact match it retries ignoring typographic quotes, dashes and spaces, then trailing whitespace per line, then `old_text` copied with line-mode `N<TAB>` prefixes; a fallback applies only with exactly the expected count, and the result names it (`"match": "typography"`, `"trailing_whitespace"`, `"line_numbers"`). A miss returns the closest lines, numbered, to retry from. An empty `old_text` is refused.
- `apply_patch`: unified diff (git headers fine), modify or create, all-or-nothing. Hunks are placed by content: their context and removed lines must match exactly, at the stated line or the nearest match after the previous hunk; header line counts are not checked. A hunk that matches nowhere exactly is retried ignoring trailing whitespace per line, then leading and trailing whitespace, then typographic quotes, dashes and spaces too (indents included, so a file indented with non-breaking spaces matches a patch indented with spaces; added lines keep the patch's indent characters), with the same placement rule (a hunk of only blank old lines is never retried). Context lines keep the file's text; when leading whitespace is ignored, the file's old lines must differ from the patch's by one consistent indent change, and the added lines get that change too. Hunks placed elsewhere or by a retry are listed in `hunks: [{"stated", "placed"}]`, a retry with `"match": "trailing_whitespace"`, `"whitespace"` or `"typography"`. Renames, copies, binary patches and a file named in two sections are refused.
- `move`/`copy`: create missing parents; an existing destination file needs `overwrite: true`, an existing directory is never replaced; `copy` of a directory needs `recursive`. A `move` to another drive copies, then deletes the source: a folder holding a symlink or junction is refused there, a failed copy is removed (the error names any it couldn't remove), and a source that can't be fully deleted (a file in use) comes back with `source_left: true` and a `note`. Just before a folder is moved, the language servers rooted in that folder or below it are stopped, waiting up to 5 s for them to exit.
- `delete`: `recursive` for non-empty folders. Read-only files are deleted too (so a folder holding a Git repository goes). A symlink or junction as the target of `delete` or `move` is refused (`invalid_arguments`): pass the folder's real path, or remove the link with `execute`. Links inside a folder are removed, never followed; a read-only file with other hard links is refused. Just before a folder is deleted, the language servers rooted in that folder or below it are stopped, waiting up to 5 s for them to exit.
- Edits return a short `diff` (capped at `edit_diff_max_bytes`, `diff_skipped` for huge or binary files) and `check` when `edit_checks` match, then `lsp` for a file a language server serves (see [`lsp`](#lsp)). Line endings and a UTF-8 BOM are kept: reads hide the BOM, edits match without it and write it back.
- `write`, `replace_text`, `multi_edit` and `apply_patch` (per file) add `changed_since_read: true` and a `note` when the file changed on disk since LocalForge last read or wrote it: re-read it before an edit that depends on surrounding lines. The edit is made anyway. The server remembers each file's modification time and size, in memory and for every client alike (calls don't say which chat sent them), after a successful `read` (as it was when the read began, so a change made during a slow read still counts) and after its own writes (including `copy` and `move` destinations), for the newest 10,000 files.
- A missing path gets similar names in the error. A relative path missing from the cwd but present from the Git root is read from there (`read`, `stat`, `list`, `search`) with a `note`; writes are not retried and name the Git-root path instead (`./name` creates a file in the cwd).

#### Checkpoints

Before `write`, `replace_text`, `multi_edit`, `apply_patch`, `delete`, `move` or `copy` changes a file, LocalForge saves the file as it was (or notes that it didn't exist), and the result names the backup: `checkpoint` (an id); for `apply_patch` a `checkpoint` per file plus `checkpoint_group`; for a `move` `checkpoint: {"source", "destination"}` plus `checkpoint_group`. A refused edit saves nothing.

- `undo` (`path`) reverts the newest LocalForge change of that file not yet undone (a `restore` counts); call it again to step further back. It is not the redo: that is `restore` with the `undo_group` it returned. A checkpoint whose restore would change nothing is skipped. An undo of either end of a `move` puts the whole move back.
- `restore` puts back one file (`checkpoint`) or every file of one call (`group`: a `checkpoint_group`). Each `restore` and `undo` backs up what it replaces first and returns `undo_group`: `restore` with `group: <undo_group>` is the redo. A file something else changed after the edit is restored anyway, with `overwrote_later_changes: true`. Every file is checked first (its backup still stored and whole, no folder now in the way, the current files small enough to back up, each and together within `checkpoint_max_bytes`, not counting files that already match their backup), so a refused restore writes nothing; one that fails midway names what it put back and, when it backed something up, the `undo_group` that reverts it (also in the error's `data`). Targets must be inside the write roots and outside `denied_paths` as they are now, and are locked like edits.
- `checkpoints` lists backups of files under the read roots (as they are now), newest first: `path` (a file, or a folder for everything under it, a deleted one too), `group`, `limit` (default 200, max 1000), `offset` (with `next_offset` while entries remain). Entries have `id`, `group`, `time`, `path`, `key` (the normalised path), `action`, `existed`, `size`, `sha256`, `after_sha256`, `undone`, `blob` (the content is still stored) and `label` (the call's action, when it has one); the reply adds `offset`, `root`, `entries` and `bytes`. It works in `READ_ONLY` mode; `restore` and `undo` don't. `checkpoints` and `restore` need no `path`, also with `require_absolute_paths`.
- A folder `delete` (with `recursive`; without it nothing is backed up, as only an empty folder can go), `move` or `copy` backs up each regular file inside (links, and folders behind a junction, are skipped) in one group: `checkpoint_group` and `checkpoint_files` (the files actually saved). A `note` names up to 5 files that couldn't be backed up (with why, when the rest has a `checkpoint_group`; in a `move`, an undo of the rest leaves them behind) and counts the links skipped (undo won't recreate them). Past 500 files, or for `delete` and `move` a file over `checkpoint_max_file_bytes` or a total over half of `checkpoint_max_bytes`, nothing is saved. Empty folders aren't recorded: a group restore brings back the files and leaves a moved or copied folder's emptied tree.
- A backup that can't be taken never blocks the change: the result has `checkpoint_skipped` (`too_large`, `too_many_files`, `too_large_group` (a folder over half of `checkpoint_max_bytes`, or the call's backups over all of it), `link` (the folder itself is a link), `error`, or `in_use`: another LocalForge process holds `checkpoint_dir` until it exits, so give each its own) and a `note`. A call with some files saved still gets `checkpoint_group`, whose restore puts back only those (one `note` names the rest); a `move` gets it only when every file was saved. When a `move`'s source can't be backed up, its destination isn't recorded as a move end either, so no undo can delete the only copy. A file the move replaced is still saved (as a `delete`), so `undo` of the destination puts it back and keeps the moved file in its `undo_group`; while the moved file is over `checkpoint_max_file_bytes` that undo refuses, so move it aside first. One `note` says so. In a folder move the files that were backed up can still be undone by path.
- Backups live in `checkpoint_dir`, outside the repos; identical content is stored once (sha256). They are dropped after `checkpoint_days` (not a call saved to in the last minute), or oldest first past `checkpoint_max_bytes` (a call over it on its own, after the limit was lowered, first; past that, not one saved to in the last minute, which may still be saving; if that left the store over the limit, or kept a call past `checkpoint_days`, the next save after that minute prunes again), a whole call at a time. Only LocalForge's own changes are covered: files that `execute`, `process` or `git` change are not. `checkpoints: false` turns it all off.

### `search`

Text or filename search under `path` (absolute, or relative to the call's `cwd`, as for `filesystem`; each `multi_search` entry takes its own `cwd`) with `glob`/`exclude` (ripgrep rules; `.git`, `.venv`, `node_modules` and similar are always excluded), `case_sensitive`, `fixed_string` (default true; false for regex), `context_lines` (0-5), `files_only` (paths only: every file without a `query`, filtered by `glob`; with one, the files whose content matches, one entry per file like `rg -l` (so `max_results` counts files), with a `note`; an empty `query` counts as none), `include_hidden`, `max_file_size_bytes`. Results are grouped by file: `[{path, matches: [{line, text, before?, after?}]}]` with `match_count`; `applied_excludes` (the excludes in force) comes only when the call passed `exclude` or found nothing. `max_results` (default 200, at most 5000) counts matches; a cut page is spread round-robin across files (`"spread": true`) and gives `total_matches` (or `total_matches_at_least` from the Python engine). Asking for more than 5000 adds a `note` when the page is cut: it holds the first matches in file order (with `offset`, in path order; with `sort: "mtime"`, the newest files; with `count`, the files with the most matches), so split by path, glob or time range for the rest. Long lines are cut to 2000 characters. A regex ripgrep's default engine rejects (look-around, backreferences) is retried with `--pcre2` when available, with a `note`. A regex neither engine compiles fails with `invalid_arguments`. In single-line mode `$` matches before a CRLF too (ripgrep runs with `--crlf`). On ripgrep 15 (Quick's 15.1.0) a character class in a glob can match `/` (`[!x]`, `[ -~]`), where ripgrep 16 and the Python engine never let it, so the engines can disagree on such globs. A ripgrep run over 60 s fails with `timeout`.

More ways to ask:

- `count: true`, for an overview: `counts: [{path, count}]` (most matches first, then path), `total` and `files` instead of lines; a count is matching lines (blocks with `multiline`), and `max_results` caps the files listed. Not with `files_only` or `max_per_file`.
- `offset` (0 or more), for complete pages: matches in path order, then line order, without the spread; the first `offset` are skipped (files with `files_only` or `count`), and `next_offset` is there when more remain. Without it, a cut page's `hint` points to it.
- `max_per_file` (1 or more): at most that many matches per file; a file cut short gets `more_in_file: true`. Not with `count`.
- `multiline: true`: a regex may span lines (ripgrep `-U --multiline-dotall`). A match is a block of consecutive matching lines (a match on the same or the next line joins it), with `line`, `end_line` and the block's lines as `text` (only the block's own last line break is dropped, so one ending in an empty line ends on it); `context_lines` go around the whole block, a line each. A line break in the query matches LF, so CRLF files need `\r?\n`.
- `sort: "mtime"` with `files_only`: newest files first, equal times in path order (default `path`). Without `files_only` it's `invalid_arguments`.
- `incomplete: true`, next to `error`, when ripgrep exits with a code other than 0, 1 or 2 (a crash): matches may be missing, so there's no `next_offset` or `hint`. Exit 2 (files it could not read) keeps only `error`: those files are skipped the same way on every page, so paging holds, unless ripgrep's `--json` output ends without its closing summary (it gave up part way): then `incomplete` too.
- A glob ripgrep can't parse (`[a`) is `invalid_arguments` with ripgrep's message, as a bad regex is; the Python engine refuses an unclosed `[` the same way.
- Known engine differences, left as they are: in `multiline` mode the Python engine matches an empty pattern at the end of the file (an extra last line ripgrep doesn't report), and ripgrep's `--crlf` matches `foo$` on `foo\r\r\n` where the Python engine doesn't.

### `git`

Presets `status`, `diff`, `log`, `show`, `branch`, `root`, plus `run` with any argument array:

```json
{"action": "run", "args": ["commit", "-m", "fix parser", "--", "src/parser.py"]}
```

- git never prompts: `GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never`, `GIT_EDITOR=true`, `GIT_SEQUENCE_EDITOR=true` (so `commit` without `-m` fails at once). Presets also get `GIT_OPTIONAL_LOCKS=0`. Values the config sets or denies are left alone.
- A git command still running after 270 s goes on in the background, as an `execute` does (`error_type: "backgrounded"`, a `process_id`), and is stopped at `default_timeout_seconds`.
- `diff` with `include_untracked: true` also shows untracked, non-ignored files as added, through a throwaway index (the real one is untouched). Each new file is cut to 8000 bytes; `untracked_files` counts them, `untracked_skipped` lists nested repositories and files over `max_file_read_bytes`. Working tree only: `--cached`, `--staged`, a revision or colour output fails with `invalid_arguments`. `status` with `include_untracked` lists every untracked file (`--untracked-files=all`, even where `status.showUntrackedFiles` hides them); other actions ignore it, with a `note`.
- `git add -A` / `--all` / `.` and staging private keys (`*.pfx`, `*.p12`, `*.pem`, `*.key`) are refused; stage explicit files.
- There is no GitHub API tool: run `gh` through `execute` after a one-time `gh auth login`.

### `execute`

Runs a command and waits. Prefer argv arrays (`{"command": ["npm", "test"], "cwd": "C:\\src\\app"}`); a string runs in `default_shell`. Arguments: `cwd`, `timeout` (seconds), `kill_on_timeout`, `idle_timeout` (seconds), `shell` (with an argv array: its items go to `default_shell` as one line, an item that is empty or holds whitespace or a quote quoted as one word and the rest as they are, so `&&`, pipes and variables in them work; Windows PowerShell 5.1 gets the quotes inside an item escaped for the program, and with `cmd`, which reads every quote as its own and ends its command at a line break, an item holding a double quote or a line break is refused), `env` (per call; nothing carries over), `input` (stdin, max 65536 chars; empty stdin otherwise). A successful result has no `command` echo; a failure (`success: false` or an `error_type`) keeps it, as does the `git` tool's.

- `idle_timeout` (alias `inactivity_timeout`; default `idle_timeout_seconds`, `0` off) stops the command's process tree once it has printed nothing on stdout or stderr for that many seconds while it still runs (once it exits, what it started is left alone), counted from launch and reset by every byte: `success: false`, `error_type: "idle_timeout"`, the output so far, and a `hint` to pass `input` or to run it with `process start` and answer with `process write`. If stopping it failed twice, the result adds `stop_error` and a `process_id`: it may still run, and `process stop` ends it. A stop still going when the call ends (a hung `taskkill`, say) gives the `process_id` too, with a `hint` that stopping is still in progress; a stop that raised after the tree was already gone sets no `stop_error`. Such a kept entry counts toward `max_processes` until it is stopped. A command moved to the background keeps its idle timeout.

- Each stream returns at most `max_inline_output_bytes`, head and tail; cut output is saved as `stdout_path`/`stderr_path` for `filesystem read` or `search`. In a direct call the two streams also share `max_reply_chars` (see [Large results](#large-results)).
- Exit codes that mean "no match" or "succeeded with info" count as success: `success: true`, the real `exit_code`, and a `note` saying what it means, so a sequential `batch` goes on. These are `rg`, `grep` or `findstr` exiting 1 with empty stderr (no matches), `robocopy` 1 to 7 (files copied or extra; 8 and up still fails), `git diff --exit-code`/`--quiet` exiting 1 (differences found) and `git grep` exiting 1 (no matches), also through the `git` tool (git's own options before the subcommand are skipped, with the value of `-C`, `-c`, `--git-dir`, `--work-tree` or `--namespace`). The program is told by argv[0]'s name (any case, `.exe` or not), or a string command's first word when it chains nothing outside quotes (`|`, `||`, `&&`, `;`, `&` or a line break) and has no escaped (`\"` before more text, or `` `" ``) or unpaired quote. A `process` entry that exits so gets the same `note` in `status`, `read` and `wait` once its output pipes close (stderr counts even if the buffer dropped it). Edit checks keep their raw exit codes.
- A command still running at its timeout (default `execute_background_after_seconds`) keeps running as a process entry: `success: false`, `error_type: "backgrounded"`, `process_id` (`exec-...`), `next_after`. Follow it with `process wait`/`read`, end it with `process stop`. `kill_on_timeout: true` stops it instead (`error_type: "timeout"`). So does a full `max_processes`. A command that exits while something it started holds its output is kept the same way. One call waits at most 270 s, as `process wait` does (Quick ends a tool call at 300 s): a longer `timeout` moves the command to the background then, with `kill_on_timeout` too, which then stops it at its timeout (`process status`, `read` and `wait` show `ended: "timeout"`; `process restart` gives the new run the same timeout, counted from the restart); either way, a full `max_processes` stops it at 270 s instead.
- On Windows a `.cmd` or `.bat` program runs through `cmd.exe`: one named with its extension or by its path, and a bare name found on PATH only as such a shim (`npx`, `npm`, `tsc`). Its path and arguments may not hold `& | < > ^ %`, quotes or line breaks (`invalid_command`: pass a string command for those). An argv command whose program cannot be found fails with `command_not_found` (on Windows with a hint to check PATH, and that a `.ps1` script runs as a string command).
- A call the client cancels (`notifications/cancelled`) stops its command (`error_type: "cancelled"`) and, as MCP says, gets no reply.
- Output is UTF-8: on Windows the server switches its console to code page 65001 and children get `PYTHONUTF8=1` unless set (pass `env: {"PYTHONUTF8": "0"}` for legacy programs). Children also get the two git no-prompt variables.
- Complex quoting (multi-line PowerShell, nested `python -c`) is easier as a script written with `filesystem write` and run by path. For ssh, use key auth with `-o BatchMode=yes` so prompts never hang.

### `process`

Actions `start` (`command`, optional `process_id`, `cwd`, `env`, `shell`, `idle_timeout`: stop it after that many seconds without output while it still runs, then `status`, `read` and `wait` show `ended: "idle_timeout"`, plus `stop_error` if stopping it failed twice; `restart` keeps it), `read` (`after` cursor from `next_after`, `limit_bytes`, `wait_ms` or `timeout` in seconds, `format` `text` or `chunks`, `grep`, `max_lines`), `wait`, `write` (stdin `text`), `status`, `list`, `restart`, `stop` (stops the whole tree; `force` kills it), `interrupt` (Ctrl+C).

`read` with `grep` (a regex) or `max_lines` returns lines, not raw chunks: `lines` (`[{stream, text}]`, finished lines of either stream in arrival order, only those `grep` matches, at most `max_lines` and about `limit_bytes`), `more: true` when more such lines remain, and `next_after` just past the last line returned, so the next `read` (or `wait`) goes on there. A line still being written comes back whole once it ends, or once its stream closes, where it arrived (or at the cursor, when that point was already passed). A plain `read` from such a cursor goes on there too, with the rest of that chunk. An invalid `grep` gives `invalid_arguments`. Without either, `read` is unchanged.

`interrupt`, or `write` with `text` exactly `"\u0003"`, sends Ctrl+C: `SIGINT` to the process group on POSIX; on Windows `CTRL_BREAK_EVENT` to the child's process group (every child starts in its own, which ignores `CTRL_C_EVENT`; it reaches a console program sharing the server's console, so a GUI program or a child with its own console may not see it). It returns `interrupted: true` and `exited` (whether it ended within about 2 s); if the signal can't be sent, `interrupted: false`, `interrupt: "unsupported"` and a `note`: use `stop`. An exited process gives `process_exited`.

`wait` blocks until the process exits, a finished output line matches the regex `pattern`, or `wait_ms` passes (default 60000, max 270000 so one call can cover a long build; `read`'s `wait_ms` still caps at 60000; `timeout`, in seconds, works as `wait_ms`), and returns `reason` (`matched`, `exited`, `timeout`), `matched`, `tail` (`tail_lines`, default 40) and `next_after`; a `wait` or plain `read` from that cursor goes on after the matched line. Use it instead of polling `read` during builds and tests. `cursor_lost: true` means older output was dropped from the buffer. Process state is in memory only: a restart forgets it, an exited process is dropped `process_ttl_seconds` after it ends (or when `max_processes` is reached, the ones that ended longest ago first), and a lookup of a dropped id says so.

### `todo`

Persistent task list: `get`, `add` (`title`), `update` (`id`, `title`, `status`: `pending`, `in_progress`, `completed`), `delete`, `clear`. Stored in `state_file`, so it survives restarts.

### `lsp`

Asks the project's language servers about code: basedpyright for `.py`/`.pyi`, typescript-language-server (with a TypeScript 5 tsserver) for TypeScript and JavaScript, csharp-ls for `.cs` in `lsp_opt_in` repos (C# also needs `"csharp"` in `lsp_languages`). One server runs per language and project root (the nearest `pyproject.toml`, `tsconfig.json`, `package.json`, `.git` and so on, inside the read roots; with none up to a read root, the root's top folder that holds the file, so a root holding several repos never becomes one server for all of them), started on first use and stopped after `lsp_idle_timeout`.

- `definition`, `references` (`include_declaration`), `implementations`, `hover` and `calls` (`direction`: `incoming` callers, the default, or `outgoing` callees) take `path` (absolute), `line` and `symbol` (the name on that line; `occurrence` for a later match) or `column`. Lines and columns are 1-based; locations come back as `{path, line, column, preview}`, at most 100. Results in `denied_paths` are left out (`omitted` counts them, with a `note`); one outside the read roots (site-packages, typeshed) keeps its path and line, with `preview: null`.
- `symbols` (`path`, `max_results` 200) is a file's outline; `workspace_symbols` (`query`, and `path` or `root` + `language`) searches a project; `diagnostics` (`path`, `max_results` 50) gives a file's errors and warnings with `total`, `counts` and `truncated`.
- `status` lists the servers (state, pid, open files, progress, reason); `stop` and `restart` (optional `language`, `root`) stop them, `restart` also clears a failed or unavailable one, and the next call starts it again.
- Results carry `status`: `ok`; `starting` (call again shortly, or pass `wait`, seconds up to 120); `unavailable` with `reason` (what to install, the opt-in, a missing tsserver); `timeout` (`busy: true` when another call held the file; `diagnostics` adds the last known set with `stale: true`); `error`. Bad input (a line past the end, a symbol not on the line, a file over 5 MB) is `invalid_arguments`.
- Servers see only LocalForge's own changes: edits, deletes, moves, copies and checkpoint restores are passed on (past 1000 such files in one folder, 20,000 entries walked or 2 s, the rest aren't and a `note` says so). After a `git checkout`, an `execute` that rewrites files or another editor, call `restart`, or results may be stale.

An edit (`write`, `replace_text`, `multi_edit`, each `apply_patch` file) of a served file waits at most twice `lsp_edit_wait` (never for a server start) and adds `lsp`: `"ok"` when it brought no new errors and fixed none; else `new_errors` (up to 20: `line`, `column`, `end_line`, `message`, `code`, `source`), `new_count` and `fixed_count`, counting only that file's own errors. A server still starting, busy with indexing or slow gives `{status, message}` (`starting`, `pending`, `timeout`; another call on the file: `{status: "busy"}`); a server that isn't installed shows `{status: "unavailable", reason}` once per language, root and reason, then nothing. No server for the file, `lsp` or `lsp_check_edits` off, a UTF-16 or binary file: no `lsp` key. One `apply_patch` checks its files within one budget, twice the largest `lsp_edit_wait` of their languages: after a `starting`, `pending`, `timeout` or `busy` block, or past it, the rest that would be checked, on a server that is starting, running, stopped, or installed but not started yet, get `{status: "skipped"}` and one `note` (call `lsp diagnostics` for them). A language server problem never fails the edit (`{status: "error", message}`). A text `read` of a served file warms it up in the background when its server is already running, so the next edit check is quicker.

## MCP hub

The `mcp` tool lets an agent use the tools of other MCP servers without adding each one to Quick. Quick fixes a connector's tool list when it registers, shows the agent only tool names, descriptions and input schemas (never server instructions or prompts), caps a connection at 100 tools and ends a call at 300 s. Behind the one fixed `mcp` tool, servers are added, searched and called at run time, their instructions reach the agent in search results, and `program` can chain their tools with file work (`lf.mcp(...)`). It is listed in every mode; `"mcp_hub": false` turns it off.

Servers live in their own file, `mcp_servers_file` (default `localforge.mcp.json` next to `localforge.json`, git-ignored here; see [`localforge.mcp.example.json`](localforge.mcp.example.json)). The shape is the usual `mcpServers` one; VS Code's top-level `servers` works too:

```json
{
  "mcpServers": {
    "playwright": {
      "command": "npx",
      "args": ["-y", "@playwright/mcp@latest", "--browser", "msedge", "--headless", "--isolated",
               "--output-dir", "${TEMP}\\playwright-mcp"],
      "description": "Browser automation (Edge, headless).",
      "per_session": true
    },
    "context7": {
      "url": "https://mcp.context7.com/mcp",
      "headers": {"Authorization": "Bearer ${CONTEXT7_API_KEY}"},
      "description": "Up-to-date library docs."
    }
  }
}
```

| Field | Default | Meaning |
|---|---|---|
| `command`, `args`, `env`, `cwd` | | A stdio server: the program (found as `execute` finds one, `.cmd`/`.bat` shims such as `npx` on Windows included), its arguments, variables added to LocalForge's environment (minus `deny_environment` names), and its folder (default `workspace_root`). |
| `url`, `headers` | | A Streamable HTTP server and the headers each request carries (a token, say). No OAuth. |
| `type` | from `command`/`url` | `stdio` or `http` (`streamable-http` and `streamableHttp` too). The old `sse` transport is refused. |
| `description` | `""` | One line, shown in `servers`, `search` and the `mcp` tool description (which lists the servers as configured at startup: at most 20, in about 1,500 characters, disabled and invalid ones marked). |
| `enabled` | `true` | `false` keeps the entry but refuses its use. |
| `per_session` | `false` | One instance per `session` argument (for a browser per chat), each with its own idle timer. |
| `timeout_seconds` | `120` | Default per `call` (max 280; Quick ends a call at 300 s). |
| `startup_timeout_seconds` | `60` | Time for `initialize` (a first `npx` run downloads the package). |
| `idle_seconds` | `600` | Stop after this long without calls; `0` never stops. |

`${NAME}` in `args`, `env`, `cwd`, `url` and `headers` comes from LocalForge's environment when the server starts; an unset name is an error that names it. The file is read again when it changes, and a server whose entry changed or went is stopped (a call that comes meanwhile gets one started from the new entry). Only a missing file counts as deleted: one that can't be read (an editor's replace or a virus scan holding it) keeps the last config and is read again on the next call, and `servers` (and an unknown server's error) shows why as `read_error` when there is no config to keep, or after 3 calls in a row; one that isn't valid JSON is reported by `servers` and refuses the other actions until it is fixed, while its servers keep running. A malformed entry is reported under its name and never stops LocalForge from starting.

Actions (every one names a server by its config name; an unknown name lists the known ones):

- `servers`: each server's type, description, `enabled`, `per_session`, `state` (`stopped`, `starting`, `running`, `failed`), `pid`, `sessions`, `last_error` (with the end of its stderr), `dropped_message` (the newest message from it, across its sessions, the hub couldn't use, and why), tool count, `listed_at` and `instructions` (about 500 characters).
- `search` (`query`, optional `server`, `limit` default 10, max 50): tools ranked by the query's words (in the tool name 3, the server name 2, description, title or annotations 1; an exact tool name first; an empty query lists every tool). Each hit has `server`, `tool`, `title` and the description cut to 300 characters, plus `inputSchema` when 10 or fewer come back; `instructions` holds each hit server's instructions once (about 2000 characters). A server with no known tool list is started to list it, all in parallel for up to 20 s; those still starting, or failed, come back under `pending`, as does one that a reload meanwhile started from a changed entry.
- `describe` (`server`, `tool`): the whole definition: `description`, `inputSchema`, `outputSchema`, `annotations`, `title`.
- `call` (`server`, `tool`, `arguments`, optional `timeout_seconds`, cut to 280 if larger, `session`): `success` (false for a result with `isError`, or a failed call, with `error_type`: `timeout`, `cancelled`, `server_exited`, `start_failed`, `server_error`, `transport` or `auth`, and `error`), `content` (text blocks as strings), or `value` instead when it is one block holding a JSON object or array (a lone number, string, `true` or `null` stays text), `structuredContent`, `resources` (resource links and embedded resources, as JSON) and images. `arguments` may come as a JSON string, and values are fixed to the tool's `inputSchema` as for LocalForge's own tools (`"2"` for an integer, `"true"` for a boolean, a JSON string for an array or object).
- `add` (`name`, `server`: the entry object, or a JSON string of one): checked (an unset `${NAME}` too), then written to the servers file, replacing one of that name; the reply shows the entry with `env` and `headers` values masked except `${NAME}` references. `remove` (`name`) deletes it and stops it. Both need a mode that writes.
- `stop` (`server`, optional `session`): stop a running server, to free a browser, say.

Lifecycle: a server starts on first use and its tool list is cached in memory and in `.localforge-mcp-cache.json` beside the state file (keyed by a hash of the entry), so later `search` calls need no start. It stops after `idle_seconds`, on `stop`, and when LocalForge exits, its process tree with it (the same job and `taskkill /T` stop as `process`; one a call replaced is waited for up to 3 s). One that exits is marked `failed` with the end of its stderr; the call it was running fails (it is not retried) and the next use starts it again. Parallel calls to one server share it. A call's timeout (its own, else the server's, at most 280 s) covers a slow start too; at the timeout, or when LocalForge's own call is cancelled, the request is cancelled downstream (`notifications/cancelled`). Long calls get LocalForge's progress notifications like any other. stdio servers' own requests are answered: `ping`, and anything else, `roots/list` too, with -32601, as LocalForge declares no client capabilities. A message the hub can't use (an id of `[1]`, say) is dropped (`servers` shows the newest one). Writes to a stdio server go through one thread, so a server that stops reading its stdin holds up neither a call (it still ends at its timeout) nor `stop` (stdin is closed with a 2 s wait, then the tree is stopped); a request that times out or is cancelled while it still waits to be written is never sent, and neither is its cancel. One that exits while something it started still holds its stdout counts as exited 2 s later. A `tools/list_changed` notification refreshes the cache. On HTTP, a 404 for the session starts a new one once; a 401 or 403 says to set a token header; a reply stream that ends without the reply, or an empty 202 for a request, fails the call at once (`transport`), and a last SSE event without its blank line still counts; `stop` sends `DELETE` for the session.

Images: a direct `call` returns each image block as MCP image content after the text (`images` counts them); one over 1.5 MB is shrunk as `filesystem` `read` shrinks one (needs the `images` extra), or left out with a note. One reply carries at most 1.5 MB of images in all (Quick's device relay drops bigger replies); the rest are left out with a note that counts them. `batch` and `program` results leave images out, undecoded, with a note. Audio is left out with a note.

Windows notes:

- `npx` resolves to `npx.cmd`, which runs through `cmd.exe`, so its path and arguments may not hold `& | < > ^ %`, quotes or line breaks (refused); for those, point `command` at `node.exe` and the package's script.
- Use `npx -y`: stdin is the MCP channel, so an install prompt would hang the start.
- Playwright writes screenshots, snapshots and console logs to `.playwright-mcp` in its `cwd` (default `workspace_root`) unless it gets `--output-dir`; `--headless` keeps the browser hidden and `--isolated` keeps each instance's profile in memory, which `per_session` needs.
- Tip: list the hub's servers (with a few words each) in the Quick connector's Description, so the agent knows to reach for `mcp` search.

Permissions: starting a stdio server needs a mode that runs commands, as `execute` does (with the same network classification of the command); an http server needs `network` other than `disabled`. Hub servers run with your permissions, outside LocalForge's path policy: see [`SECURITY.md`](SECURITY.md).

## Advanced features

`batch`, `multi_search`, `program` and `filesystem` `multi_edit` need `"advanced_features": true` in `localforge.json` (default false). Off, they are not listed, and a call to them fails like any unknown tool, action or argument.

```json
{
  "workspace_root": "C:\\src\\my-app",
  "advanced_features": true
}
```

- `batch`: up to 16 calls (`{"tool", "arguments", "label"}`) in one request, in parallel; distinct paths run concurrently and edits to one file serialize. Results come back with `index` and `label`; a failing call is reported on its own. With `"sequential": true` calls run in order and stop at the first failure (an error or `success: false`); the rest come back `skipped`, with `completed` and `stopped_at`. A sequential run that outlasts `execute_background_after_seconds` skips the calls left. All calls of one batch share 280 s (Quick ends a tool call at 300 s): once that is used, an `execute` or `git` command still running moves to the background (with `kill_on_timeout` it is still stopped at its own timeout), a `process wait`, `process read` or `mcp call` stops waiting, and edit checks are cut short (see `edit_check_timeout_seconds`). Entries may name `bash`, `shell`, `sh`, `powershell`, `pwsh`, `cmd` (run as `execute`, in `default_shell`) or `grep`, `rg`, `ripgrep` (run as `search`), with a `note`. Nested `batch` and `program` entries are refused.
- `multi_search`: up to 16 `search` entries (with optional `label`) in parallel; a bad entry fails only itself. `ranges: true` answers "what should I read": every entry's matches become `[line - range_pad, end + range_pad]` (default 3, at most 200), merged per file when they overlap or have at most `range_gap` lines between them (default 5), and ranked by how many searches hit them, then hits: `ranges: [{path, start, end, hits, searches}]` (labels, or indexes when unlabelled), at most `max_ranges` (20), plus `total_ranges`. `range_text: true` adds each range's numbered lines (`N<TAB>line`), reading each file once and keeping only the lines its ranges cover (a UTF-8 byte order mark and one CR per line dropped); a range that gets text has its `end` cut to the file's last line. About 20,000 characters in all (in a direct call, what fits `max_reply_chars` beside the ranges, counted as JSON): a range that doesn't fit, or whose file can't be read any more or is binary (a NUL in its first 8 KB), comes without text, smaller ones after it still get theirs, and a `note` counts those left without. A file is keyed by its real path, so one file reached from two `cwd`s or spellings is one range (spelled as the first entry that hit it). A `count` or `files_only` entry gets an `invalid_arguments` error, as it has no lines to make ranges from. With `ranges`, entries keep only `index`, `label`, `match_count`, `error`, and `truncated` and `incomplete` (when true); the result gets `incomplete: true` too when any entry had it, as ranges may then be missing.
- `multi_edit`: several exact replacements (`edits`, up to 32, each with `old_text`, `new_text`, optional `expected_occurrences` or `replace_all`) to one file, applied in order, validated end-to-end and written once; one failing edit leaves the file untouched.
- `program`: a Python program that calls the other tools in the server and returns only its result; see below.

**Warning:** These features can cause Quick agents to have issues: responses often get interrupted for various reasons, and sub-agents especially can get stuck. The cause hasn't been found and it happens often. Use at your own risk.

### `program`

Runs a Python program in the server that calls the other tools as `lf.<tool>(**arguments)`; only what it returns goes back, so a program can chain calls and cut big results down before the model sees them.

```json
{"code": "hits = lf.search(query=\"TODO\", path=r\"C:\\src\\app\")\nreturn [f[\"path\"] for f in hits[\"results\"]]"}
```

- `code` is plain synchronous Python; a top-level `return x` sends `x` back (no `return`: `null`). Tuples and sets come back as lists; any other value JSON can't hold as its `str()`, with a `warnings` line.
- `lf.<tool>` takes the direct tool's arguments as keywords and goes through the same checks, call log and state as a direct call: processes, todos and the runtime cwd are the ones direct calls see (`workspace` `set_cwd` moves it for every chat). Results are plain dicts. A refused call raises `LocalForgeError` (`.type` is the error code, `.message`, `.data`); a command that fails returns `success: false`. Every tool but `program` is there; `lf.batch` and `lf.multi_search` run calls in parallel. A thread the program starts can't call tools once the program has returned (`ProgramStop`).
- `print()` goes to `logs`, one entry per line, up to 5,000,000 characters (later prints are dropped, with a warning). Other writes to `sys.stdout` (`pprint`, `sys.stdout.write`) go to the server's stderr. `os.system` and subprocess output a program does not capture write to the server's stdout itself and can break the connection. A program must not read stdin (`input()`, `sys.stdin`): it carries the client's requests.
- `keep(name=value, ...)` saves pickled copies: in the session's later programs each name is a ready variable, of the same type (a set stays a set). `forget(name, ...)` drops those, `forget()` all of the session. A name must be an identifier no program already has (`lf`, `keep`, `forget`, `print`, `LocalForgeError`, a builtin). Functions and classes a program defines can't be kept (define them again in the next program), nor can a value pickle refuses. `session` (default `default`) picks whose values a program gets: one server serves every chat and task, so a background task passes a unique one. Values are bound when a program starts, so `keep()` and `forget()` show from the next program on, and a `keep()` stays when the program fails afterwards. All sessions together hold up to 50 MB of pickled data; past that the least recently kept values go first, and one `keep()` over 50 MB is refused. Memory only: a restart loses them.
- Reply: `ok`; `value`, or `error` with `kind` (`ParseError`, `ExecutionFailure`, `ToolFailure` for a `LocalForgeError` the program didn't catch, `InvalidDataValue`, `TimeoutExceeded`, `ToolCallLimitExceeded`, `InternalError`) and `message` (with the program's line); `logs`; `warnings`; `kept` (the session's names); `calls` (`tool`, `status`, `input`). After a run that succeeded, `calls` lists only the calls that failed (including `success: false`) or were still running (`interrupted`: they may still finish), and `completed` counts the rest per tool; a failed run lists every call and is an error result (`isError`). A reply over 30,000 bytes (a direct call's: over the room, the smaller of `max_reply_chars` and `max_result_bytes`, in characters) is saved whole to `spill_dir` (`lf-program-result-*.json`) and comes back as `spilled` (`path`, `bytes`), the first and last 5 calls (`calls_omitted` counts the rest; the file has every one) and a `preview` of up to 4,000 bytes.
- Limits: `timeout_seconds` (default `program_timeout_seconds`, at most `program_max_timeout_seconds`) and `program_max_calls`. Past either, every `lf.*` call raises `ProgramStop`, and a program running plain Python gets it raised in (a `BaseException`, so `except Exception` lets it through). A call in flight is not stopped: the reply comes back about a second after the limit, with that call `interrupted`, and the call finishes in the background. A blocking call outside `lf` (`time.sleep(999)`, a socket read) runs on until it returns, though the reply comes back on time; its thread, and a helper that keeps stopping it, stay until then. A long C call that holds the GIL (a regex that backtracks for minutes, say) holds up the whole server, every chat's calls included, until it returns.
- A client cancel (`notifications/cancelled`) stops the program the same way, and the request gets no reply. Calls it was running are not cancelled.
- It is not a sandbox: see [Safety notes](#safety-notes).

## Large results

A direct `tools/call` reply holds at most `max_reply_chars` characters (default 19,500), counted on its compact JSON as sent: Quick shows a local tool's text block whole up to 20,000 characters and only a 1,000-character preview past that. The calls a `batch` or `program` makes get whole results; the batch's or program's own reply is held to the cap.

Quick shows a reply as an error when it has `isError` (a refused call, invalid arguments, a `program` with `ok: false`) or its top-level `success` is `false` (a failed `execute` or `git` command, an `mcp` `call` that failed or got an error result; not a `batch` whose entry failed), and it shows and counts such a reply as its whole result envelope escaped again: `58 + len(json.dumps(text))` with Python's defaults, `text` being the reply as sent (where a quote of the output is already `\"` and a newline `\n`), so a character of the output counts 1 for printable ASCII, 3 for a newline, carriage return, tab, backspace or form feed, 4 for a quote or backslash, 7 for another control character below space, 6 for DEL and other non-ASCII and 12 for an emoji or another character outside the Basic Multilingual Plane. While the cap is on, every such reply is held to the room on that count as well as to `max_result_bytes`, cut the same way as other replies, and a cut result's leading `note` says it was counted as Quick shows an error (a refused call's reply keeps only `code` and `message`). Other replies are counted as sent.

Tools stop early where they can, with their usual continuation (direct calls only):

- `filesystem` `read` in line mode counts each line as the JSON it becomes and stops at the line that would pass the room; `next_line` continues.
- A byte-mode `read` (`full: true`, a plain read of a file up to `read_outline_bytes`, `offset` or `max_bytes`) returns the bytes that fit, in whole code units, at a line end when one is in the second half, with `truncated: true`, `next_offset` (pass it as `offset`) and a `note`. A byte read that `max_bytes` or `max_file_read_bytes` stopped has `next_offset` too, in any call, after a whole character: `bytes_returned` can be up to 3 less than `max_bytes`, or up to 3 more when it is under 4 and the page would hold only part of one character (never more than 3 past `max_bytes`, even when invalid bytes never end one). `truncated` means the file goes on past the page. A negative `max_bytes` is refused in byte mode (line mode ignores `max_bytes`); `0` means `max_file_read_bytes`.
- A document `read` lowers `max_chars` to the characters whose JSON fits, measured on the text it got (one more extraction at most), with a `note`; `next_page` and `next_offset` work as usual.
- `list` and `checkpoints` hold the entries that fit, with `truncated: true`, `next_offset` and a `note`; `checkpoints` takes `offset` for the next page. Both give `next_offset` whenever entries remain past `limit` too, in any call; with a `path` or `group`, `checkpoints`' `entries` and `bytes` still count the whole store, and a `note` says so.
- `search` holds the matches (or files, or counts) that fit, spread over the files as before or, with `offset`, in path order (the reply then carries that `offset`), with `truncated: true`, `total_matches`, a `note` saying how many of how many, and `next_offset`, or a `hint` naming the `max_results` that pages through every match (offset 0, then each `next_offset`). A match too long for the room on its own has its context lines cut, farthest from it first, then its text (`...[line cut: N chars]`), so paging goes on. `multi_search` entries share the room: those under a level stay whole, the rest are cut the same way. `range_text` holds what fits beside the ranges, counted as JSON.
- `execute` and `git` share the room between stdout and stderr, head and tail, each stream keeping a fair share; a cut stream is saved whole (`stdout_path`/`stderr_path`).
- `process read` returns the whole chunks that fit, in the order they came, with `truncated: true` (with `grep` or `max_lines`, the lines that fit, with `more: true`); continue from `next_after`. `process wait` keeps the last lines of `tail` that fit (`tail_truncated`), and a `matched` line over a quarter of the room keeps its head (`...[line cut: N chars]`).
- `workspace map` lowers `budget_tokens` until the reply fits, with a line in `notes`.
- `program` saves a reply over the room whole, as it does one over 30,000 bytes without the cap.

What is still over the room is cut by the server, biggest parts first, so smaller ones stay whole, and a `note` leading the reply says what was cut and that one reply holds at most that many characters. Numbered `read` content is cut at a line end, with `line_end`, `next_line` and `truncated` updated; when not even its first line fits, that line is cut too (`...[line cut: N chars]`) and `next_line` goes past it; search results keep the matches that fit, with their counts: a page in path order (a search given `offset`) keeps `next_offset` where its kept matches end, a spread one names the `max_results` to page with (a first match too long is cut itself, its context lines and then its text, keeping `next_offset` when no match was left out); stdout and stderr keep head and tail and get their saved path; byte-mode content and any other string keep their head, at a line end when one is in the second half, and are saved whole first as raw text in `spill_dir`, with a marker `...[cut: whole in <file>, rest from line N (byte B)]` that a line-range or `offset` read of the file continues (a byte-mode read at offset 0 also names the `line_start` that reads the rest of the file, and one whose page ends before the file does keeps `next_offset` where it goes on). Paths, ids, notes, hints and continuation keys are never cut. A `batch` gives each entry a share of the room, a level over the entries' sizes (those under it stay whole), and cuts an entry over its share alone, the same way, its lists last, so an entry of many small items (a todo or process list) takes only its share and, unless the room is too small for them all, every entry stays in the list; entries never run again. When many small items are still over, lists keep their first items (`...[cut: showing K of N items; the whole reply is in result_path]`) and the whole reply is saved as JSON (`result_path`); a page (`list`, `checkpoints`, a paged `search`) then gets `next_offset` after the items kept, so following it skips none. One reply saves at most 33 files, 32 cut parts and the whole reply: past that, cut parts are only in the whole reply, and their markers say so (`...[cut: K of N characters shown; the whole reply is in result_path]`). Still over, or not an object, the reply becomes `{note, result_path, preview}`, `preview` being the start of its JSON. When saving fails, markers and notes say so instead of naming a file (`...[cut: K of N characters shown; saving the whole text failed]`, `saving the whole reply failed`, `result_path` null). An error reply over the room (counted as Quick counts an error, see above) or `max_result_bytes` keeps its `code` and `message`, the message cut and saved the same way; when only its other fields are too long, the message keeps its start and names the file holding the whole error (`...[cut: the whole error is in <file>]`).

With `max_reply_chars` `0`, only `max_result_bytes` holds: any tool result over it is saved whole as JSON in `spill_dir` and the reply keeps its fields with long strings and lists cut (to fit a quarter of `max_result_bytes`), plus `result_too_large: true`, `bytes`, `result_path` and a `hint`. Paths and ids are never cut; cursors that described the cut value are dropped, so continue from `result_path`. With the cap on, a reply whose bytes pass `max_result_bytes` is fitted again to fewer characters (a quarter of `max_result_bytes` on the last try, which always holds them), and that preview stays the last resort. An error reply over `max_result_bytes` keeps its `code` and `message`, the message cut and saved whole as above.

Either way only `lf-*` files in `spill_dir` are pruned, the newest 500 kept, so the file a marker names lives until 500 newer saves. Saved files can hold anything a tool returned: do not share one `spill_dir` between configs with different policies.

## Safety notes

- Not a sandbox: allowed commands run with your Windows permissions, and build scripts, package hooks, Git hooks and interpreters can reach anything you can. For untrusted agents or repositories use a low-privilege account, VM or container. See [`SECURITY.md`](SECURITY.md).
- The dedicated tools resolve links before checking roots and `denied_paths`; a check-to-use race with a swapped reparse point remains possible.
- `READ_ONLY` refuses every write; `READ_ONLY` and `WORKSPACE` refuse every command (`execution_denied`).
- Secret-looking variables are filtered from children, and output gets basic secret redaction. Neither is complete.
- `AGENTS.md`/`CLAUDE.md` from a repository steer the agent; set `project_instruction_files` to `[]` (or `load_project_instructions` to `false`) for untrusted code.
- There is no approval tool: approving calls is the MCP host's job.
- `program` (with `advanced_features`) runs agent-written Python inside the server, with your permissions: only its `lf.*` calls go through LocalForge's checks. `open()`, `os`, `shutil`, `subprocess`, sockets and `ctypes` skip roots, `denied_paths`, `mode` and `network`, so give `program` the host approval rule you give `execute`, or leave `advanced_features` off.
- `mcp` hub servers run with your permissions and outside the path policy, and `mcp` `add` lets the agent register a command, as `execute` lets it run one; set `mcp_hub` to `false` where that is too much.
- Language servers run code from the repository they serve (tsserver plugins, Python import hooks, MSBuild for C#), so turning `lsp` on for a repo trusts it as much as building it; C# is opt-in per repo. Servers get LocalForge's environment minus `deny_environment`.

## Limitations

- Started programs end when the server exits, however it exits, through a kill-on-close Windows job (`kill_children_on_exit`). Exception: Microsoft Store (MSIX) apps, including a Store Python and venvs made from it, start in their package's own job and can outlive the server and a job-based stop. Make the venv from a python.org install.
- On POSIX, children end only on `process stop`/`restart` or a clean server exit, and Windows-only behaviour (job objects, code page, read-only delete) does not apply.
- Process state is in memory and does not survive a restart; the `todo` list does.
- Network detection is conservative and cannot see inside scripts.
- Writes are atomic at replacement but may not keep every filesystem metadata attribute.
- Transport is stdio, or HTTP with `--http` (plain JSON replies, no SSE or sessions; see [Remote access](#remote-access-http)).

## Checking Quick's limits

Some limits are set to what Quick did in December 2026 (Quick 1.2.4760): it shows a local tool's text result whole up to 20,000 characters (its code points; past that, a 1,000-character preview), counts a result it shows as an error as 58 + `len(json.dumps(text))`, ends a tool call at 300 s without sending a cancel, sends no progress token, and carries a 1.64 MB image but drops a 1.95 MB one. `max_reply_chars`, the 270 s and 280 s caps and the 1.5 MB image limit follow from these. Quick can change them in a cloud update, and only the agent sees the effect, so measure them again now and then with [`scripts/quick_probe.py`](scripts/quick_probe.py), a small MCP server (standard library only):

1. Add a second **Local** MCP connection: Name `quickprobe`, Command `C:\path\to\localforge-mcp\.venv\Scripts\python.exe` (any Python 3.11 or newer works), Arguments `-u C:\path\to\localforge-mcp\scripts\quick_probe.py`.
2. In a chat on that PC, have the agent call `info` (Quick's client name and version, and `baseline`: the expected values, each with the LocalForge setting that depends on it), then, several calls in one turn: `reply` at 20,000 and 20,001 characters, also with `kind` `mixed` and with `error` `flag` and `success_false`; `wait` 295 and 305 s; `image` at 1,500,000, 1,640,000 and 1,950,000 bytes; then `info` again for progress tokens and cancels. A `reply` result arrived whole when its `PROBE-END` line is there (its last line, or with `success_false` its JSON's last field), and Quick's preview of a cut one shows Quick's count of it.
3. Remove the connection.

When a value has changed, change the LocalForge settings its `baseline` entry names and the baseline in `quick_probe.py` together.

## Development

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m compileall -q agent_runtime
```

See [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`CHANGELOG.md`](CHANGELOG.md).

## License

MIT, see [`LICENSE`](LICENSE).
