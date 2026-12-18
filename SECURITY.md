# Security

## Boundary

LocalForge MCP applies application-level policy before its dedicated tools touch files or launch processes. It is not an operating-system sandbox. Any allowed command runs with the Windows permissions of the user running LocalForge MCP and may access resources outside configured roots through child processes, scripts, interpreters, package hooks, Git hooks, or native APIs.

Use a dedicated low-privilege Windows account, VM, container, AppContainer, or restricted token if untrusted agent output or repository content is in scope. Use Windows Firewall or a controlled proxy for enforceable network restrictions.

Existing symlinks and junctions are resolved before policy checks. A check-to-use race remains possible if another process can replace a path with a reparse point between validation and access.

Saved output: oversized `execute` output and tool results are written to `spill_dir` (default: a per-config folder under `%TEMP%\localforge-results`), even in `READ_ONLY` mode, and that folder is added to the read roots. Saved files can hold anything a tool returned, so do not point two configs with different policies at the same `spill_dir`. `denied_paths` still apply inside it.

Edit checks: `edit_checks` commands run after every edit of a matching file, with the agent-chosen path substituted for `{path}`. They need a mode that allows process execution and run like any `execute` call. Keep them as argv arrays; routing one through a shell lets a crafted file name inject commands.

Project instructions: `workspace get` returns `AGENTS.md`/`CLAUDE.md` from the repository, and the tool description tells the agent to follow them. An untrusted repository can use these files to steer the agent. Set `project_instruction_files` to `[]` when working on untrusted code.

Programs: with `advanced_features`, the `program` tool runs Python from the agent inside the LocalForge process, with its permissions. Only the program's `lf.*` tool calls go through policy; plain Python (`open()`, `os`, `shutil`, `subprocess`, sockets, `ctypes`) does not, in any mode, so `READ_ONLY`, the roots, `denied_paths` and `network` do not bind a program. Treat `program` like an unrestricted `execute`: leave `advanced_features` off where that is too much, or have the host approve each call. A program can also stop or crash the server (`os._exit`, native code), which ends the connection for every chat. Values kept with `keep()` are pickled and unpickled inside the server; only programs write them.

HTTP transport: `--http PORT` binds `127.0.0.1` and serves MCP only at `/mcp/<http_token>` (constant-time comparison: GET, POST and DELETE on any other path get 404, other methods 501 before any check; request lines are not logged). On Windows the port is not shared (`SO_REUSEADDR` off): another account can't listen beside the server, and a second LocalForge on the port fails to start, so an old server can't keep answering after a token change. Each read or write on a connection times out after 30 s. The token is the whole of the authentication: there is no OAuth, and the token travels in the URL, so a tunnel, proxy or browser history that records URLs can leak it. Anyone with the URL can do everything the server can, `program` included. Use a long random token, HTTPS in front, and change the token if the URL may have leaked.

Git-root retry: a relative path missing from the runtime cwd can be resolved from the Git root instead, for reads (`read`, `stat`, `list`, `search`). The path found there goes through the same read policy (roots, `denied_paths`) as any other; writes are never retried there (a `write` of such a path is refused, naming the Git-root path, so it cannot create a look-alike file in the cwd).

Untracked diff: `git` `diff` with `include_untracked` runs `git ls-files`, `git rev-parse`, `git add --intent-to-add` and both `git diff` runs (against the real index, then the throwaway one) itself, outside `execute`, under the same command policy as a plain `git diff`. The add goes to a fresh throwaway index (`GIT_INDEX_FILE` in the temp folder, deleted afterwards); the real index is never touched.

Images: with the optional `images` extra installed, `filesystem` `read` hands an image file over the 1.5 MB limit to Pillow, which decodes it in the LocalForge process to return a smaller copy. A crafted image can then reach Pillow's decoders (Pillow's own decompression-bomb limit stays on); leave the extra out where that is unwanted. Smaller images and every image without the extra are returned as raw bytes, never decoded.

Internal git and ripgrep: the `git` tool, `workspace get`'s git calls and `search` run git and `rg` by the full path found in the `PATH` entries, never from the current folder (a bare name on Windows would also run a `git.exe` planted there). On Windows only `git.exe`/`rg.exe` count, never a `.cmd`/`.bat` or `.com` earlier on `PATH`: Python runs a `.cmd`/`.bat` through `cmd.exe`, which treats `&` and `|` in the arguments (a folder name, say) as commands, and a bare name only ever ran the `.exe`. `pwsh` for string commands is found the same way, then in its install folders; `rg` on Windows then in AWS Quick's app folder (`%LOCALAPPDATA%\Programs\quickwork\resources\bin\rg.exe`). User commands in `execute` and `process` are resolved as before, but classified slightly differently for `network`: the program's folder no longer counts toward network detection, and `git.exe` (bare or full path) `push`/`pull`/`fetch`/`clone` is now treated as network (it used to slip through).

## Reporting

Do not open a public issue for an exploitable vulnerability. Use the repository security-advisory channel configured by the maintainer.
