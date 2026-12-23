"""The mcp tool: other MCP servers' tools behind one LocalForge tool."""
import base64
import json
import sys
import time
from pathlib import Path

import pytest
from agent_runtime.errors import RuntimeFault
from test_runtime import make

FAKE = str(Path(__file__).with_name("fake_mcp_server.py"))
made = []


@pytest.fixture(autouse=True)
def stop_hub_servers():
    yield
    while made:
        made.pop().cleanup()


def hub(tmp_path, servers, key="mcpServers", **kwargs):
    path = tmp_path / "localforge.mcp.json"
    path.write_text(json.dumps({key: servers}))
    kwargs.setdefault("mcp_servers_file", str(path))
    kwargs.setdefault("state_file", str(tmp_path / "state.json"))
    server = make(tmp_path, **kwargs)
    made.append(server)
    return server


def fake(**extra):
    return {"command": sys.executable, "args": ["-u", FAKE], **extra}


def mcp(lf, **args):
    return lf.call("mcp", args)


def entry(server, name):
    return next(item for item in mcp(server, action="servers")["servers"] if item["name"] == name)


def test_servers_lists_the_config_without_starting_anything(tmp_path):
    server = hub(tmp_path, {"fake": fake(description="A fake server."),
                            "web": {"url": "https://example.invalid/mcp", "enabled": False}})
    fake_entry, web = entry(server, "fake"), entry(server, "web")
    assert fake_entry["type"] == "stdio" and fake_entry["description"] == "A fake server."
    assert fake_entry["state"] == "stopped" and fake_entry["enabled"] is True and fake_entry["per_session"] is False
    assert web["type"] == "http" and web["enabled"] is False


def test_the_vs_code_servers_key_works_too(tmp_path):
    server = hub(tmp_path, {"fake": fake()}, key="servers")
    assert entry(server, "fake")["type"] == "stdio"


def test_search_starts_the_server_lists_every_page_and_ranks_by_name_first(tmp_path):
    server = hub(tmp_path, {"fake": fake(description="Test tools.")})
    found = mcp(server, action="search", query="screenshot")
    assert found["hits"][0]["server"] == "fake" and found["hits"][0]["tool"] == "screenshot"
    assert "inputSchema" in found["hits"][0]
    assert found["instructions"] == {"fake": "Fake server: use echo to test."}
    assert entry(server, "fake")["state"] == "running" and entry(server, "fake")["tools"] == 13
    # A word in the name beats the same word in a description; an exact name comes first.
    assert mcp(server, action="search", query="add numbers")["hits"][0]["tool"] == "add_numbers"
    assert mcp(server, action="search", query="echo")["hits"][0]["tool"] == "echo"
    assert mcp(server, action="search", query="nothing-like-this")["hits"] == []
    # An empty query lists the server's tools, across every page.
    assert len(mcp(server, action="search", query="", server="fake", limit=50)["hits"]) == 13


def test_schemas_come_inline_only_for_ten_hits_or_fewer(tmp_path):
    server = hub(tmp_path, {"one": fake(), "two": fake()})
    hits = mcp(server, action="search", query="", limit=50)["hits"]
    assert len(hits) == 26 and not any("inputSchema" in hit for hit in hits)
    assert all(len(hit["description"]) <= 300 for hit in hits)
    hits = mcp(server, action="search", query="", server="one")["hits"]
    assert len(hits) == 10 and all("inputSchema" in hit for hit in hits)


def test_describe_gives_the_whole_tool(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    tool = mcp(server, action="describe", server="fake", tool="add_numbers")
    assert tool["title"] == "Adder" and tool["inputSchema"]["properties"]["a"] == {"type": "integer"}
    with pytest.raises(RuntimeFault, match="echo"):
        mcp(server, action="describe", server="fake", tool="ecko")


def test_call_returns_text_json_and_errors(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    assert mcp(server, action="call", server="fake", tool="echo", arguments={"message": "hi"}) == {
        "success": True, "content": ["hi"]}
    added = mcp(server, action="call", server="fake", tool="add_numbers", arguments={"a": 1, "b": 2})
    # One JSON text block comes back parsed, once.
    assert added == {"success": True, "value": {"sum": 3, "loud": None, "tags": None}}
    failed = mcp(server, action="call", server="fake", tool="fail")
    assert failed["success"] is False and failed["content"] == ["it broke"]
    mixed = mcp(server, action="call", server="fake", tool="mixed")
    assert mixed["structuredContent"] == {"n": 1}
    assert [item["type"] for item in mixed["resources"]] == ["resource_link", "resource"]
    assert "audio" in mixed["note"]


def test_only_an_object_or_array_text_comes_back_parsed(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    # A lone scalar would come back changed: 1.10 as 1.1, NaN as invalid JSON, true as a bool.
    for text in ("1.10", "NaN", "1e999", "true", "null", '"quoted"', "12345678901234567890.5"):
        assert mcp(server, action="call", server="fake", tool="echo", arguments={"message": text}) == {
            "success": True, "content": [text]}
    assert mcp(server, action="call", server="fake", tool="echo", arguments={"message": "[1, 2]"})["value"] == [1, 2]


def test_an_unknown_server_names_the_known_ones(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    with pytest.raises(RuntimeFault, match="Known servers: fake"):
        mcp(server, action="call", server="nope", tool="echo")


def test_arguments_sent_as_text_are_fixed_to_the_tool_schema(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    added = mcp(server, action="call", server="fake", tool="add_numbers",
                arguments=json.dumps({"a": "2", "b": "3", "loud": "true", "tags": '["x"]'}))
    assert added["value"] == {"sum": 5, "loud": True, "tags": ["x"]}


def test_server_requests_get_answers(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    asked = mcp(server, action="call", server="fake", tool="ask_client")["value"]
    # LocalForge declares no roots capability, so roots/list is a method it does not have.
    assert asked["ping"] == {} and asked["roots"]["code"] == -32601 and asked["sampling"]["code"] == -32601


def test_list_changed_refreshes_the_tool_list(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    def names():
        return [hit["tool"] for hit in mcp(server, action="search", query="late")["hits"]]
    assert "late" not in names()
    mcp(server, action="call", server="fake", tool="grow")
    for _ in range(50):
        if "late" in names():
            break
        time.sleep(0.1)
    assert names()[0] == "late"


def test_a_server_that_fails_to_start_shows_why(tmp_path):
    broken = {"command": sys.executable, "args": ["-c", "print('oops, no MCP here'); import sys; sys.exit(1)"]}
    server = hub(tmp_path, {"broken": broken, "fake": fake()})
    found = mcp(server, action="search", query="echo")
    assert found["hits"][0]["server"] == "fake"
    assert [item["server"] for item in found["pending"]] == ["broken"]
    assert found["pending"][0]["state"] == "failed"
    assert "oops, no MCP here" in entry(server, "broken")["last_error"]


def test_bad_entries_are_refused_with_a_clear_message(tmp_path, monkeypatch):
    monkeypatch.delenv("HUB_TEST_UNSET", raising=False)
    server = hub(tmp_path, {"old": {"type": "sse", "url": "https://example.invalid/sse"},
                            "unset": fake(env={"X": "${HUB_TEST_UNSET}"})})
    assert "sse" in entry(server, "old")["last_error"] and entry(server, "old")["state"] == "failed"
    with pytest.raises(RuntimeFault, match="HUB_TEST_UNSET"):
        mcp(server, action="call", server="unset", tool="echo")


def test_nan_and_infinite_timeouts_are_refused(tmp_path):
    nan = float("nan")
    # json.loads reads NaN, and every comparison with it is False.
    server = hub(tmp_path, {"t": fake(timeout_seconds=nan), "s": fake(startup_timeout_seconds=nan),
                            "i": fake(idle_seconds=nan), "fake": fake()})
    for name, key in (("t", "timeout_seconds"), ("s", "startup_timeout_seconds"), ("i", "idle_seconds")):
        assert key in entry(server, name)["last_error"]
    for bad in (nan, float("inf")):
        with pytest.raises(RuntimeFault, match="timeout_seconds must be a positive number"):
            mcp(server, action="call", server="fake", tool="echo", timeout_seconds=bad)


def test_a_huge_timeout_is_clamped_not_an_overflow(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    # 10**400 is no float, but it is finite: it counts as the longest allowed call.
    out = mcp(server, action="call", server="fake", tool="echo", arguments={"message": "hi"}, timeout_seconds=10**400)
    assert out["content"] == ["hi"]


@pytest.mark.parametrize("kind", [["stdio"], {"a": 1}])
def test_a_malformed_type_is_reported_and_does_not_stop_startup(tmp_path, kind):
    server = hub(tmp_path, {"bad": {"type": kind, "command": "x"}, "fake": fake()})
    assert "type must be stdio or http" in entry(server, "bad")["last_error"]
    assert mcp(server, action="call", server="fake", tool="echo", arguments={"message": "hi"})["content"] == ["hi"]
    with pytest.raises(RuntimeFault, match="type must be stdio or http"):
        mcp(server, action="add", name="worse", server={"type": kind, "command": "x"})


def test_a_malformed_type_in_the_servers_file_of_a_loaded_config_does_not_stop_startup(tmp_path):
    from agent_runtime.config import Config
    from agent_runtime.server import Server
    servers = {"bad": {"type": ["stdio"], "command": "x"}, "fake": fake()}
    (tmp_path / "servers.json").write_text(json.dumps({"mcpServers": servers}))
    config = tmp_path / "localforge.json"
    config.write_text(json.dumps({"workspace_root": str(tmp_path), "mcp_servers_file": "servers.json"}))
    server = Server(Config.load(str(config)))
    made.append(server)
    assert "mcp" in [item["name"] for item in server.tools()]
    assert "type must be stdio or http" in entry(server, "bad")["last_error"]
    assert entry(server, "fake")["state"] == "stopped"


def test_mcp_is_listed_with_the_configured_servers_and_can_be_turned_off(tmp_path):
    server = hub(tmp_path, {"fake": fake(description="A fake server.")})
    tool = next(item for item in server.tools() if item["name"] == "mcp")
    assert "search" in tool["description"] and tool["description"].endswith("fake: A fake server.")
    off = make(tmp_path, mcp_hub=False)
    assert "mcp" not in [item["name"] for item in off.tools()]


def test_the_config_file_sets_where_the_servers_file_is(tmp_path):
    from agent_runtime.config import Config
    from agent_runtime.server import Server
    config = tmp_path / "localforge.json"

    def load(**keys):
        config.write_text(json.dumps({"workspace_root": str(tmp_path), **keys}))
        return Config.load(str(config))
    assert load().mcp_servers_file == str(tmp_path / "localforge.mcp.json")
    for bad, message in (({"mcp_servers_file": ""}, "mcp_servers_file"), ({"mcp_hub": "yes"}, "mcp_hub")):
        with pytest.raises(ValueError, match=message):
            load(**bad)
    # A relative file is found next to localforge.json, not in the current folder.
    (tmp_path / "hub").mkdir()
    (tmp_path / "hub" / "servers.json").write_text(json.dumps({"mcpServers": {"fake": fake()}}))
    server = Server(load(mcp_servers_file="hub/servers.json"))
    made.append(server)
    assert [item["name"] for item in mcp(server, action="servers")["servers"]] == ["fake"]


def test_the_description_lists_at_most_20_servers_in_1500_characters(tmp_path):
    def listed(servers):
        server = hub(tmp_path, servers)
        text = next(item for item in server.tools() if item["name"] == "mcp")["description"]
        assert "need a mode that writes" in text
        return text.split("Configured at startup (`servers` shows the current ones): ")[1]
    servers = {f"s{n:02}": fake(description="Some tools.") for n in range(30)}
    servers["s00"]["enabled"] = False
    shown = listed(servers)
    assert shown.startswith("s00: Some tools. (disabled); s01: Some tools.")
    assert shown.endswith("; s19: Some tools.; … 10 more, see `servers`")
    shown = listed({f"l{n}": fake(description="x" * 200) for n in range(10)})
    assert shown.endswith("… 3 more, see `servers`") and len(shown) <= 1600


class FakeHttp:
    """A Streamable HTTP MCP server on 127.0.0.1, in a thread."""

    def __init__(self, token=None):
        import http.server
        import threading
        self.token, self.seen, self.sessions, self.count = token, [], set(), 0
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body=b"", kind="application/json", headers=()):
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                if body:
                    self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_DELETE(self):
                fake.seen.append(("DELETE", self.headers))
                fake.sessions.discard(self.headers.get("Mcp-Session-Id"))
                self._send(200)

            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                # The headers object, which looks names up in any case (urllib sends Mcp-protocol-version).
                fake.seen.append((message.get("method"), self.headers))
                if fake.token and self.headers.get("Authorization") != f"Bearer {fake.token}":
                    return self._send(401, b'{"error": "unauthorized"}')
                method, request_id = message.get("method"), message.get("id")
                if method == "initialize":
                    fake.count += 1
                    session = f"session-{fake.count}"
                    fake.sessions.add(session)
                    body = {"jsonrpc": "2.0", "id": request_id, "result": {
                        "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake-http", "version": "1"}, "instructions": "Say hello."}}
                    return self._send(200, json.dumps(body).encode(), headers=[("Mcp-Session-Id", session)])
                if self.headers.get("Mcp-Session-Id") not in fake.sessions:
                    return self._send(404)
                if request_id is None:
                    return self._send(202)
                if method == "tools/list":
                    tools = [{"name": "hello", "description": "Greet someone.",
                              "inputSchema": {"type": "object", "properties": {"who": {"type": "string"}}}},
                             {"name": "stream", "description": "Answer over an SSE stream.",
                              "inputSchema": {"type": "object", "properties": {}}}]
                    tools += [{"name": edge, "description": "An SSE edge case.",
                               "inputSchema": {"type": "object", "properties": {}}}
                              for edge in ("noreply", "unterminated", "multiline", "empty")]
                    body = {"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}}
                    return self._send(200, json.dumps(body).encode())
                name = message["params"]["name"]
                if name == "hello":
                    who = message["params"]["arguments"].get("who")
                    body = {"jsonrpc": "2.0", "id": request_id,
                            "result": {"content": [{"type": "text", "text": f"hello {who}"}]}}
                    return self._send(200, json.dumps(body).encode())
                if name == "empty":
                    return self._send(202)
                events = [{"jsonrpc": "2.0", "method": "notifications/progress",
                           "params": {"progressToken": 1, "progress": 1}},
                          {"jsonrpc": "2.0", "id": request_id,
                           "result": {"content": [{"type": "text", "text": "streamed"}]}}]
                if name == "noreply":
                    events.pop()
                body = "".join(f"event: message\ndata: {json.dumps(event)}\n\n" for event in events)
                if name == "unterminated":
                    body = body[:-1]  # no blank line after the last event
                if name == "multiline":
                    body = "".join(f"data: {line}\n" for line in json.dumps(events[-1], indent=1).splitlines()) + "\n"
                return self._send(200, body.encode(), kind="text/event-stream")

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/mcp"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def web():
    servers = []

    def start(token=None):
        servers.append(FakeHttp(token))
        return servers[-1]
    yield start
    for item in servers:
        item.close()


def test_http_servers_answer_in_json_and_sse_with_the_session_and_version_headers(tmp_path, web, monkeypatch):
    fake_web = web(token="abc")
    monkeypatch.setenv("HUB_TEST_TOKEN", "abc")
    server = hub(tmp_path, {"web": {"url": fake_web.url, "headers": {"Authorization": "Bearer ${HUB_TEST_TOKEN}"}}})
    assert entry(server, "web")["type"] == "http"
    assert mcp(server, action="call", server="web", tool="hello", arguments={"who": "you"})["content"] == ["hello you"]
    assert mcp(server, action="call", server="web", tool="stream")["content"] == ["streamed"]
    found = mcp(server, action="search", query="greet")
    assert found["hits"][0]["tool"] == "hello" and found["instructions"] == {"web": "Say hello."}
    calls = [headers for method, headers in fake_web.seen if method == "tools/call"]
    assert all(h["MCP-Protocol-Version"] == "2025-06-18" and h["Mcp-Session-Id"] == "session-1" for h in calls)
    assert all("text/event-stream" in h["Accept"] for h in calls)
    server.cleanup()
    assert fake_web.seen[-1][0] == "DELETE" and fake_web.seen[-1][1]["Mcp-Session-Id"] == "session-1"


def test_an_ended_http_session_is_started_again_once(tmp_path, web):
    fake_web = web()
    server = hub(tmp_path, {"web": {"url": fake_web.url}})
    mcp(server, action="call", server="web", tool="hello", arguments={"who": "a"})
    fake_web.sessions.clear()
    assert mcp(server, action="call", server="web", tool="hello", arguments={"who": "b"})["content"] == ["hello b"]
    assert fake_web.count == 2


def test_an_http_server_without_its_token_says_how_to_set_one(tmp_path, web):
    fake_web = web(token="abc")
    server = hub(tmp_path, {"web": {"url": fake_web.url}})
    failed = mcp(server, action="call", server="web", tool="hello")
    assert failed["success"] is False and "Authorization: Bearer ${NAME}" in failed["error"]
    assert "needs a token" in entry(server, "web")["last_error"]


def test_an_http_request_that_gets_no_reply_fails_at_once(tmp_path, web):
    server = hub(tmp_path, {"web": {"url": web().url}})
    # An SSE stream with no reply in it, and an empty 202.
    for tool in ("noreply", "empty"):
        started = time.monotonic()
        failed = mcp(server, action="call", server="web", tool=tool, timeout_seconds=5)
        assert failed["error_type"] == "transport" and "without a reply" in failed["error"]
        assert time.monotonic() - started < 3


def test_sse_replies_over_several_data_lines_or_without_a_last_blank_line_are_read(tmp_path, web):
    server = hub(tmp_path, {"web": {"url": web().url}})
    for tool in ("multiline", "unterminated"):
        assert mcp(server, action="call", server="web", tool=tool, timeout_seconds=5)["content"] == ["streamed"]


def test_http_servers_need_the_network(tmp_path, web):
    server = hub(tmp_path, {"web": {"url": web().url}}, network="disabled")
    with pytest.raises(RuntimeFault, match="network"):
        mcp(server, action="call", server="web", tool="hello")


def test_add_and_remove_change_the_servers_file_and_mask_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_TEST_SECRET", "s3cret")
    server = hub(tmp_path, {})
    path = tmp_path / "localforge.mcp.json"
    added = mcp(server, action="add", name="fake",
                server=json.dumps(fake(env={"API_KEY": "${HUB_TEST_SECRET}", "PLAIN": "literal-secret"})))
    assert added["entry"]["env"] == {"API_KEY": "${HUB_TEST_SECRET}", "PLAIN": "***"}
    # The file keeps the reference, not the value.
    assert json.loads(path.read_text())["mcpServers"]["fake"]["env"]["API_KEY"] == "${HUB_TEST_SECRET}"
    assert mcp(server, action="call", server="fake", tool="echo", arguments={"message": "x"})["content"] == ["x"]
    mcp(server, action="add", name="fake", server=fake(description="Replaced."))
    assert entry(server, "fake")["description"] == "Replaced."
    with pytest.raises(RuntimeFault, match="sse"):
        mcp(server, action="add", name="old", server={"type": "sse", "url": "https://example.invalid/sse"})
    with pytest.raises(RuntimeFault, match="HUB_TEST_NOT_SET"):
        mcp(server, action="add", name="unset", server=fake(env={"X": "${HUB_TEST_NOT_SET}"}))
    assert list(json.loads(path.read_text())["mcpServers"]) == ["fake"]
    mcp(server, action="remove", name="fake")
    assert json.loads(path.read_text())["mcpServers"] == {}
    assert mcp(server, action="servers")["servers"] == []
    with pytest.raises(RuntimeFault, match="Unknown mcp server"):
        mcp(server, action="remove", name="fake")


def test_add_needs_a_mode_that_writes(tmp_path):
    server = hub(tmp_path, {}, mode="READ_ONLY")
    with pytest.raises(RuntimeFault, match="read-only"):
        mcp(server, action="add", name="fake", server=fake())


def test_stop_frees_a_running_server_and_the_next_call_starts_it_again(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    first = mcp(server, action="call", server="fake", tool="whoami")["content"][0]
    assert mcp(server, action="stop", server="fake")["stopped"] == ["default"]
    assert entry(server, "fake")["state"] == "stopped"
    assert mcp(server, action="call", server="fake", tool="whoami")["content"][0] != first


def test_a_changed_servers_file_is_read_again_and_stops_what_changed(tmp_path):
    server = hub(tmp_path, {"fake": fake(), "other": fake()})
    mcp(server, action="call", server="fake", tool="whoami")
    mcp(server, action="call", server="other", tool="whoami")
    path = tmp_path / "localforge.mcp.json"
    path.write_text(json.dumps({"mcpServers": {"fake": fake(timeout_seconds=30), "new": fake()}}))
    assert [item["name"] for item in mcp(server, action="servers")["servers"]] == ["fake", "new"]
    assert entry(server, "fake")["state"] == "stopped"
    assert not server.hub.instances


def test_a_servers_file_that_cannot_be_read_keeps_the_last_config(tmp_path, monkeypatch):
    server = hub(tmp_path, {"fake": fake()})
    pid = mcp(server, action="call", server="fake", tool="whoami")["content"][0]
    path = tmp_path / "localforge.mcp.json"
    path.write_text(json.dumps({"mcpServers": {"fake": fake(), "new": fake()}}))
    read_text = Path.read_text

    def locked(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "The process cannot access the file because another process has locked it")
        return read_text(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", locked)
    # An editor or a virus scan holds it: the running server stays.
    assert mcp(server, action="call", server="fake", tool="whoami")["content"][0] == pid
    monkeypatch.setattr(Path, "read_text", read_text)
    # The next call reads it again.
    assert [item["name"] for item in mcp(server, action="servers")["servers"]] == ["fake", "new"]
    assert mcp(server, action="call", server="fake", tool="whoami")["content"][0] == pid


def test_a_servers_file_that_cannot_be_looked_at_keeps_the_last_config(tmp_path, monkeypatch):
    import os
    server = hub(tmp_path, {"fake": fake()})
    pid = mcp(server, action="call", server="fake", tool="whoami")["content"][0]
    path, stat, fails = tmp_path / "localforge.mcp.json", os.stat, [1]

    def held(target, *args, **kwargs):
        if target == path and fails[0]:
            fails[0] -= 1
            raise PermissionError(13, "Access is denied")
        return stat(target, *args, **kwargs)
    monkeypatch.setattr(os, "stat", held)
    # An editor's replace, say: not a deleted file, so the config and the running server stay, and nothing is said.
    listed = mcp(server, action="servers")
    assert [item["name"] for item in listed["servers"]] == ["fake"] and "read_error" not in listed
    assert mcp(server, action="call", server="fake", tool="whoami")["content"][0] == pid
    # Three calls in a row are said, and the next good look clears it.
    fails[0] = 3
    assert ["read_error" in mcp(server, action="servers") for _ in range(3)] == [False, False, True]
    assert "read_error" not in mcp(server, action="servers")
    assert mcp(server, action="call", server="fake", tool="whoami")["content"][0] == pid


def test_a_servers_file_that_can_never_be_read_says_why(tmp_path):
    folder = tmp_path / "servers"
    folder.mkdir()
    server = hub(tmp_path, {}, mcp_servers_file=str(folder))
    listed = mcp(server, action="servers")
    assert listed["servers"] == [] and "can't be read" in listed["read_error"]
    with pytest.raises(RuntimeFault, match="Known servers: none .the servers file .* can't be read"):
        mcp(server, action="call", server="fake", tool="echo")


def test_a_half_saved_servers_file_is_reported_and_keeps_its_servers_running(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    pid = mcp(server, action="call", server="fake", tool="whoami")["content"][0]
    path = tmp_path / "localforge.mcp.json"
    good = path.read_text()
    path.write_text(good[:-5])
    assert "can't be used" in mcp(server, action="servers")["error"]
    assert entry(server, "fake")["state"] == "running"
    with pytest.raises(RuntimeFault, match="can't be used"):
        mcp(server, action="call", server="fake", tool="whoami")
    # Fixed (with another size, so it is read again): the same server answers.
    path.write_text(good + " ")
    assert mcp(server, action="call", server="fake", tool="whoami")["content"][0] == pid


def test_a_reload_while_search_waits_for_a_start_does_not_break_it(tmp_path):
    import threading
    server = hub(tmp_path, {"slow": fake(env={"FAKE_HANG_START": "1"}), "fake": fake()})
    mcp(server, action="search", query="echo", server="fake")
    replies = []
    worker = threading.Thread(target=lambda: replies.append(mcp(server, action="search", query="echo")))
    worker.start()
    # The search started slow and waits for it; meanwhile its entry goes.
    assert until(lambda: ("slow", "default") in server.hub.instances)
    (tmp_path / "localforge.mcp.json").write_text(json.dumps({"mcpServers": {"fake": fake()}}))
    server.hub.reload()
    worker.join(30)
    assert replies and replies[0]["hits"][0]["tool"] == "echo"


def test_a_server_whose_entry_a_reload_changes_as_search_starts_it_is_pending(tmp_path, monkeypatch):
    server = hub(tmp_path, {"fake": fake()})
    instance = server.hub._instance

    def reload_first(name, *args, **kwargs):
        # Between search's look at the config and the start: the server runs, but from another entry.
        (tmp_path / "localforge.mcp.json").write_text(json.dumps({"mcpServers": {"fake": fake(timeout_seconds=30)}}))
        server.hub.reload()
        return instance(name, *args, **kwargs)
    monkeypatch.setattr(server.hub, "_instance", reload_first)
    found = mcp(server, action="search", query="echo")
    assert found["hits"] == [] and found["pending"] == [{"server": "fake", "state": "running"}]


def alive(pid):
    if sys.platform == "win32":
        import subprocess
        listed = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in listed
    import os
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def until(check, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.1)
    return check()


def test_an_idle_server_stops_and_starts_again_on_the_next_call(tmp_path):
    server = hub(tmp_path, {"fake": fake(idle_seconds=0.5)})
    pid = int(mcp(server, action="call", server="fake", tool="whoami")["content"][0])
    assert until(lambda: entry(server, "fake")["state"] == "stopped")
    assert until(lambda: not alive(pid))
    assert int(mcp(server, action="call", server="fake", tool="whoami")["content"][0]) != pid


def test_a_crash_fails_the_call_shows_stderr_and_the_next_call_restarts(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    first = mcp(server, action="call", server="fake", tool="whoami")["content"][0]
    crashed = mcp(server, action="call", server="fake", tool="crash")
    assert crashed["success"] is False and crashed["error_type"] == "server_exited"
    assert "crashing now" in crashed["error"]
    assert entry(server, "fake")["state"] == "failed" and "crashing now" in entry(server, "fake")["last_error"]
    assert mcp(server, action="call", server="fake", tool="whoami")["content"][0] != first


def test_per_session_servers_run_one_instance_per_session(tmp_path):
    server = hub(tmp_path, {"fake": fake(per_session=True)})
    a = mcp(server, action="call", server="fake", tool="whoami", session="a")["content"][0]
    b = mcp(server, action="call", server="fake", tool="whoami", session="b")["content"][0]
    assert a != b and mcp(server, action="call", server="fake", tool="whoami", session="a")["content"][0] == a
    assert entry(server, "fake")["sessions"] == ["a", "b"]
    assert mcp(server, action="stop", server="fake", session="a")["stopped"] == ["a"]
    assert entry(server, "fake")["sessions"] == ["b"]


def test_cleanup_stops_every_server_it_started(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    pid = int(mcp(server, action="call", server="fake", tool="whoami")["content"][0])
    server.cleanup()
    assert until(lambda: not alive(pid))


def test_a_call_during_a_reload_gets_a_server_started_from_the_new_entry(tmp_path):
    import threading
    server = hub(tmp_path, {"lingers": fake(env={"FAKE_LINGER": "1"}), "fake": fake()})
    mcp(server, action="call", server="lingers", tool="whoami")
    first = mcp(server, action="call", server="fake", tool="whoami")["content"][0]
    (tmp_path / "localforge.mcp.json").write_text(json.dumps({"mcpServers": {
        "lingers": fake(env={"FAKE_LINGER": "1"}, timeout_seconds=30), "fake": fake(timeout_seconds=30)}}))
    # This reload stops lingers first, which takes 2 s (it ignores the end of its stdin), then fake.
    reloading = threading.Thread(target=server.hub.reload)
    reloading.start()
    assert until(lambda: ("lingers", "default") not in server.hub.instances)
    second = mcp(server, action="call", server="fake", tool="whoami")
    reloading.join(10)
    assert second["success"] is True and second["content"][0] != first


def test_an_in_flight_call_whose_entry_a_reload_changes_ends_and_the_next_uses_the_new_entry(tmp_path):
    import threading
    log = tmp_path / "fake.log"
    server = hub(tmp_path, {"fake": fake(env={"FAKE_LOG": str(log)})})
    first = mcp(server, action="call", server="fake", tool="whoami")["content"][0]
    replies = []
    worker = threading.Thread(target=lambda: replies.append(
        mcp(server, action="call", server="fake", tool="slow", arguments={"seconds": 20})))
    worker.start()
    assert until(lambda: " slow" in log.read_text())
    (tmp_path / "localforge.mcp.json").write_text(json.dumps({"mcpServers": {"fake": fake(timeout_seconds=30)}}))
    started = time.monotonic()
    second = mcp(server, action="call", server="fake", tool="whoami")
    worker.join(10)
    assert replies[0]["error_type"] == "server_exited" and time.monotonic() - started < 10
    assert second["success"] is True and second["content"][0] != first
    assert until(lambda: not alive(int(first)))


def test_the_idle_reaper_spares_a_server_a_call_just_picked_up(tmp_path, monkeypatch):
    import threading
    server = hub(tmp_path, {"fake": fake(idle_seconds=0.3)})
    mcp(server, action="call", server="fake", tool="whoami")
    stop, replies = server.hub._stop, []

    def call_first(inst, *args, **kwargs):
        # The reaper chose it as idle; a call picks it up before the stop goes through.
        if threading.current_thread().name == "localforge-hub-idle" and not replies:
            threading.Thread(target=lambda: replies.append(mcp(
                server, action="call", server="fake", tool="slow", arguments={"seconds": 1}))).start()
            until(lambda: inst.busy)
        return stop(inst, *args, **kwargs)
    monkeypatch.setattr(server.hub, "_stop", call_first)
    assert until(lambda: replies, seconds=10)
    assert replies[0]["success"] is True


def test_a_stop_while_a_server_starts_ends_its_process(tmp_path, monkeypatch):
    import threading
    import agent_runtime.hub as hub_module
    gate, pids, replies = threading.Event(), [], []
    track = hub_module.job_track

    def slow_track(pid):
        pids.append(pid)
        gate.wait(10)
        return track(pid)
    monkeypatch.setattr(hub_module, "job_track", slow_track)
    server = hub(tmp_path, {"fake": fake()})
    worker = threading.Thread(target=lambda: replies.append(mcp(server, action="call", server="fake", tool="whoami")))
    worker.start()
    # Its process runs, but the hub has no connection to close yet.
    assert until(lambda: pids)
    assert mcp(server, action="stop", server="fake")["stopped"] == ["default"]
    gate.set()
    worker.join(10)
    assert replies[0]["success"] is False
    assert until(lambda: not alive(pids[0]))


@pytest.mark.parametrize("how", ["stop", "close_all"])
def test_a_stop_while_a_server_answers_initialize_ends_its_process(tmp_path, monkeypatch, how):
    import threading
    import agent_runtime.hub as hub_module
    pids, replies = [], []
    track = hub_module.job_track
    monkeypatch.setattr(hub_module, "job_track", lambda pid: pids.append(pid) or track(pid))
    # It reads nothing for 60 s, so the start waits in open for initialize's answer.
    server = hub(tmp_path, {"fake": fake(env={"FAKE_HANG_START": "1"})})
    worker = threading.Thread(target=lambda: replies.append(mcp(server, action="call", server="fake", tool="whoami")))
    worker.start()

    def waiting():
        inst = server.hub.instances.get(("fake", "default"))
        return inst is not None and inst.conn is not None and inst.conn._pending
    assert until(waiting)
    started = time.monotonic()
    if how == "stop":
        assert mcp(server, action="stop", server="fake")["stopped"] == ["default"]
    else:
        server.hub.close_all()
    worker.join(10)
    assert replies[0]["success"] is False and time.monotonic() - started < 8
    assert until(lambda: not alive(pids[0]))


def test_a_start_that_fails_after_the_process_began_ends_it(tmp_path, monkeypatch):
    import agent_runtime.hub as hub_module
    pids = []

    def broken_track(pid):
        pids.append(pid)
        raise OSError("no job object")
    monkeypatch.setattr(hub_module, "job_track", broken_track)
    # It writes nothing and reads nothing for 60 s, so only a stop ends it.
    server = hub(tmp_path, {"fake": fake(env={"FAKE_HANG_START": "1"})})
    failed = mcp(server, action="call", server="fake", tool="whoami")
    assert failed["error_type"] == "start_failed" and "no job object" in failed["error"]
    assert until(lambda: not alive(pids[0]))


def test_a_call_that_read_its_entry_just_before_a_reload_leaves_no_process_behind(tmp_path, monkeypatch):
    import threading
    import agent_runtime.hub as hub_module
    pids, raced = [], []
    track = hub_module.job_track
    monkeypatch.setattr(hub_module, "job_track", lambda pid: pids.append(pid) or track(pid))
    server = hub(tmp_path, {"fake": fake()})
    spec_of = server.hub._spec

    def racing(name):
        spec = spec_of(name)
        if sys._getframe(1).f_code.co_name == "_instance" and not raced:
            # The entry changes in a reload that runs as soon as it can after _instance read it.
            raced.append(True)
            servers = {"mcpServers": {"fake": fake(timeout_seconds=30)}}
            (tmp_path / "localforge.mcp.json").write_text(json.dumps(servers))
            reloading = threading.Thread(target=server.hub.reload)
            reloading.start()
            reloading.join(1)
        return spec
    monkeypatch.setattr(server.hub, "_spec", racing)
    for _ in range(2):
        mcp(server, action="call", server="fake", tool="whoami")
    server.hub.close_all()
    assert pids and until(lambda: not any(alive(pid) for pid in pids), 15)


def test_a_call_after_the_entry_changed_stops_the_old_instance_and_registers_the_new_one(tmp_path):
    from agent_runtime.hub import key_of
    server = hub(tmp_path, {"fake": fake()})
    old_pid = int(mcp(server, action="call", server="fake", tool="whoami")["content"][0])
    old = server.hub.instances[("fake", "default")]
    # The entry changes without a reload (a reload would stop the old one itself).
    spec = server.hub.specs["fake"]
    server.hub.specs = {**server.hub.specs, "fake": {**spec, "timeout_seconds": spec["timeout_seconds"] + 1}}
    new_pid = int(mcp(server, action="call", server="fake", tool="whoami")["content"][0])
    new = server.hub.instances[("fake", "default")]
    assert new is not old and new.key == key_of(server.hub.specs["fake"]) and new_pid != old_pid
    assert until(lambda: not alive(old_pid)) and old.state == "stopped"


def test_a_call_that_retries_a_failed_instance_stops_it_and_registers_the_new_one(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    mcp(server, action="call", server="fake", tool="crash", timeout_seconds=10)
    old = server.hub.instances[("fake", "default")]
    assert until(lambda: old.state == "failed")
    again = mcp(server, action="call", server="fake", tool="echo", arguments={"message": "again"})
    assert again["content"] == ["again"]
    assert server.hub.instances[("fake", "default")] is not old and until(lambda: old.state == "stopped")


def test_close_all_waits_for_the_stop_of_an_instance_a_call_replaced(tmp_path, monkeypatch):
    server = hub(tmp_path, {"fake": fake()})
    mcp(server, action="call", server="fake", tool="whoami")
    old = server.hub.instances[("fake", "default")]
    spec = server.hub.specs["fake"]
    server.hub.specs = {**server.hub.specs, "fake": {**spec, "timeout_seconds": spec["timeout_seconds"] + 1}}
    stop, stopped = server.hub._stop, []

    def slow_stop(inst, idle=False):
        if inst is old:
            time.sleep(0.5)
        stop(inst, idle)
        stopped.append(inst)
    monkeypatch.setattr(server.hub, "_stop", slow_stop)
    assert server.hub._instance("fake") is not old  # its old one is being stopped in the background
    server.hub.close_all()
    assert old in stopped


def test_a_call_that_fails_its_checks_leaves_the_old_instance_running_and_not_unstopped(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    old_pid = int(mcp(server, action="call", server="fake", tool="whoami")["content"][0])
    old = server.hub.instances[("fake", "default")]
    spec = server.hub.specs["fake"]
    server.hub.specs = {**server.hub.specs, "fake": {**spec, "cwd": str(tmp_path / "missing")}}
    with pytest.raises(RuntimeFault, match="cwd is not a folder"):
        server.hub._instance("fake")
    assert server.hub.instances[("fake", "default")] is old and alive(old_pid)
    assert old not in server.hub._unstopped  # still in instances: close_all stops it once, not twice


def test_a_stopper_that_fails_to_start_stops_the_replaced_instance_inline(tmp_path, monkeypatch):
    import threading
    server = hub(tmp_path, {"fake": fake()})
    old_pid = int(mcp(server, action="call", server="fake", tool="whoami")["content"][0])
    spec = server.hub.specs["fake"]
    server.hub.specs = {**server.hub.specs, "fake": {**spec, "timeout_seconds": spec["timeout_seconds"] + 1}}
    failed = []

    class Flaky(threading.Thread):
        def start(self):
            if self.name == "localforge-hub-stop" and not failed:
                failed.append(True)
                raise RuntimeError("can't start new thread")
            super().start()
    monkeypatch.setattr(threading, "Thread", Flaky)
    server.hub._instance("fake")
    assert failed and until(lambda: not alive(old_pid)) and not server.hub._stoppers
    # A stopper close_all finds unstarted must not end close_all early.
    server.hub._stoppers.add(Flaky(target=lambda: None))
    server.hub.close_all()


def test_a_replaced_instance_whose_inline_stop_failed_is_stopped_by_close_all(tmp_path, monkeypatch):
    import threading
    server = hub(tmp_path, {"fake": fake()})
    old_pid = int(mcp(server, action="call", server="fake", tool="whoami")["content"][0])
    old = server.hub.instances[("fake", "default")]
    spec = server.hub.specs["fake"]
    server.hub.specs = {**server.hub.specs, "fake": {**spec, "timeout_seconds": spec["timeout_seconds"] + 1}}
    stop, calls = server.hub._stop, []

    def failing_once(inst, idle=False):
        calls.append(inst)
        if inst is old and len(calls) == 1:
            raise OSError("could not stop it")
        stop(inst, idle)

    class Flaky(threading.Thread):
        def start(self):
            if self.name == "localforge-hub-stop":
                raise RuntimeError("can't start new thread")
            super().start()
    monkeypatch.setattr(threading, "Thread", Flaky)
    monkeypatch.setattr(server.hub, "_stop", failing_once)
    server.hub._instance("fake")  # its old one gets the inline stop, which fails
    assert alive(old_pid)
    server.hub.close_all()
    assert until(lambda: not alive(old_pid))


def test_close_all_stops_an_instance_a_call_is_just_replacing(tmp_path, monkeypatch):
    import threading
    server = hub(tmp_path, {"fake": fake()})
    old_pid = int(mcp(server, action="call", server="fake", tool="whoami")["content"][0])
    spec = server.hub.specs["fake"]
    server.hub.specs = {**server.hub.specs, "fake": {**spec, "timeout_seconds": spec["timeout_seconds"] + 1}}
    entered, release = threading.Event(), threading.Event()
    real_thread, started = threading.Thread, []

    class Held(real_thread):
        def __init__(self, *args, **kwargs):
            if kwargs.get("name") == "localforge-hub-stop":
                entered.set()  # out of instances, its stopper not yet registered
                release.wait(10)
            super().__init__(*args, **kwargs)

        def start(self):
            if self.name == "localforge-hub-stop":
                started.append(self)
            super().start()
    monkeypatch.setattr(threading, "Thread", Held)
    call = real_thread(target=server.hub._instance, args=("fake",), daemon=True)
    call.start()
    try:
        assert entered.wait(10)
        server.hub.close_all()
        assert until(lambda: not alive(old_pid))
    finally:
        release.set()
        call.join(10)
    assert not started  # close_all was done by then: the call stopped the old one inline, in no stopper thread
    server.hub.close_all()


def test_a_start_thread_that_fails_to_start_leaves_a_failed_instance_the_next_call_replaces(tmp_path, monkeypatch):
    import threading
    server = hub(tmp_path, {"fake": fake()})
    failed = []

    class Flaky(threading.Thread):
        def start(self):
            if getattr(self._target, "__name__", "") == "_start" and not failed:
                failed.append(True)
                raise RuntimeError("can't start new thread")
            super().start()
    monkeypatch.setattr(threading, "Thread", Flaky)
    with pytest.raises(RuntimeError):
        server.hub._instance("fake")
    inst = server.hub.instances[("fake", "default")]
    assert inst.state == "failed" and inst.ready.is_set(), inst.state
    assert int(mcp(server, action="call", server="fake", tool="whoami")["content"][0]) > 0
    assert server.hub.instances[("fake", "default")] is not inst


def test_a_server_stopped_before_its_start_runs_starts_no_process(tmp_path, monkeypatch):
    import agent_runtime.hub as hub_module
    pids = []
    track = hub_module.job_track
    monkeypatch.setattr(hub_module, "job_track", lambda pid: pids.append(pid) or track(pid))
    server = hub(tmp_path, {"fake": fake()})
    start = server.hub._start

    def stopped_first(inst, plan):
        server.hub._stop(inst)
        start(inst, plan)
    monkeypatch.setattr(server.hub, "_start", stopped_first)
    failed = mcp(server, action="call", server="fake", tool="whoami")
    assert failed["error_type"] == "start_failed" and pids == []


def test_an_mcp_call_in_a_sequential_batch_stops_when_its_call_has_no_time_left(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_runtime.server.CALL_SECONDS", 4)
    server = hub(tmp_path, {"fake": fake()})
    assert mcp(server, action="call", server="fake", tool="echo", arguments={"message": "up"})["success"]

    def slow(seconds):
        return {"tool": "mcp", "arguments": {"action": "call", "server": "fake", "tool": "slow",
                                              "arguments": {"seconds": seconds}}}
    started = time.monotonic()
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "batch", "arguments": {"sequential": True, "calls": [slow(1.5), slow(30)]}}})
    out = json.loads(reply["result"]["content"][0]["text"])
    first, second = (entry["result"] for entry in out["results"])
    assert first["success"] and second["success"] is False and second["error_type"] == "timeout", out
    assert time.monotonic() - started < 4 + 2, out


def test_a_malformed_message_does_not_stop_the_reader(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    assert mcp(server, action="call", server="fake", tool="bad_id", timeout_seconds=5)["content"] == ["fine"]
    assert mcp(server, action="call", server="fake", tool="echo", arguments={"message": "x"})["content"] == ["x"]
    # The last one dropped shows in servers.
    dropped = entry(server, "fake")["dropped_message"]
    assert "[1]" in dropped and "TypeError" in dropped


def test_servers_shows_the_newest_dropped_message_across_sessions(tmp_path):
    server = hub(tmp_path, {"fake": fake(per_session=True)})
    for session, n in (("a", 1), ("b", 2), ("a", 3)):
        mcp(server, action="call", server="fake", tool="bad_id", arguments={"n": n}, session=session,
            timeout_seconds=10)
    # Session a's instance comes first, but its [3] is the last one dropped.
    assert "[3]" in entry(server, "fake")["dropped_message"]


def test_a_server_that_exits_while_its_child_holds_stdout_fails_the_call(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    mcp(server, action="call", server="fake", tool="whoami")
    started = time.monotonic()
    gone = mcp(server, action="call", server="fake", tool="orphan", timeout_seconds=20)
    assert gone["error_type"] == "server_exited" and time.monotonic() - started < 10
    assert entry(server, "fake")["state"] == "failed"


def test_a_server_that_stops_reading_blocks_neither_the_call_nor_the_stop(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    mcp(server, action="call", server="fake", tool="deaf", arguments={"seconds": 8})
    # More than a pipe holds, to a server that reads nothing for 8 s.
    started = time.monotonic()
    slow = mcp(server, action="call", server="fake", tool="echo", arguments={"message": "x" * 3_000_000},
               timeout_seconds=1)
    assert slow["error_type"] == "timeout" and time.monotonic() - started < 4
    started = time.monotonic()
    assert mcp(server, action="stop", server="fake")["stopped"] == ["default"]
    assert time.monotonic() - started < 5


def test_a_request_given_up_while_it_waits_to_be_written_is_never_sent_nor_cancelled(tmp_path):
    log = tmp_path / "fake.log"
    server = hub(tmp_path, {"fake": fake(env={"FAKE_LOG": str(log)})})
    mcp(server, action="call", server="fake", tool="deaf", arguments={"seconds": 10})
    # More than a pipe holds keeps the writer busy, so whoami waits behind it until it times out.
    big = mcp(server, action="call", server="fake", tool="echo", arguments={"message": "x" * 3_000_000},
              timeout_seconds=1)
    late = mcp(server, action="call", server="fake", tool="whoami", timeout_seconds=1)
    assert big["error_type"] == late["error_type"] == "timeout"
    # Answered once the server reads again, so all that was queued before it is out (or dropped).
    after = mcp(server, action="call", server="fake", tool="echo", arguments={"message": "after"}, timeout_seconds=30)
    assert after["content"] == ["after"]
    lines = log.read_text().splitlines()
    sent = {line.split()[1] for line in lines if line.startswith("tools/call ")}
    cancelled = [str(json.loads(line.split(" ", 1)[1])["requestId"]) for line in lines
                 if line.startswith("notifications/cancelled ")]
    assert not any(line.endswith(" whoami") for line in lines)
    # The big one was on its way: its cancel still goes, and no other.
    assert len(cancelled) == 1 and cancelled[0] in sent


def test_a_given_up_initialize_is_dropped_without_being_remembered_for_a_cancel(tmp_path):
    import os
    from agent_runtime.hub import Stdio
    server = hub(tmp_path, {"fake": fake()})
    conn = Stdio("fake", [sys.executable, "-u", FAKE], str(tmp_path), dict(os.environ), server.processes, False)
    try:
        # Nobody waits for either (neither is pending): the writer drops them. Only the call can have a cancel.
        conn._send({"jsonrpc": "2.0", "id": 98, "method": "initialize", "params": {}})
        conn._send({"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "echo"}})
        conn.notify("notifications/test")
        assert until(conn._outbox.empty)
        time.sleep(0.2)  # the last one was taken: what came before it is done
        assert conn._unsent == {99}
    finally:
        conn.close()


def test_parallel_calls_share_one_start_and_run_side_by_side(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    server = hub(tmp_path, {"fake": fake()})

    def call(tool, **arguments):
        return mcp(server, action="call", server="fake", tool=tool, arguments=arguments)
    with ThreadPoolExecutor(8) as pool:
        assert len({reply["content"][0] for reply in pool.map(lambda _: call("whoami"), range(8))}) == 1
        started = time.monotonic()
        replies = list(pool.map(lambda _: call("slow", seconds=1), range(8)))
    assert all(reply["content"] == ["done"] for reply in replies) and time.monotonic() - started < 5


def test_search_skips_a_server_that_just_failed_to_start_but_call_retries(tmp_path, monkeypatch):
    import agent_runtime.hub as hub_module
    starts = tmp_path / "starts.txt"
    code = f"open({str(starts)!r}, 'a').write('x'); import sys; sys.exit(1)"
    server = hub(tmp_path, {"broken": {"command": sys.executable, "args": ["-c", code]}})
    for _ in range(2):
        assert mcp(server, action="search", query="x")["pending"][0]["state"] == "failed"
    assert starts.read_text() == "x"
    assert mcp(server, action="call", server="broken", tool="x")["error_type"] == "start_failed"
    assert starts.read_text() == "xx"
    # After RETRY_SECONDS (60), search tries again too.
    monkeypatch.setattr(hub_module, "RETRY_SECONDS", 0)
    mcp(server, action="search", query="x")
    assert starts.read_text() == "xxx"


def test_arguments_that_do_not_fit_the_schema_are_refused_before_the_call(tmp_path):
    log = tmp_path / "fake.log"
    server = hub(tmp_path, {"fake": fake(env={"FAKE_LOG": str(log)})})
    with pytest.raises(RuntimeFault, match="Invalid argument value"):
        mcp(server, action="call", server="fake", tool="add_numbers", arguments={"a": "two", "b": 3})
    assert "tools/call" not in log.read_text()


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe runs .cmd shims on Windows only")
def test_a_cmd_shim_refuses_arguments_cmd_exe_would_read_as_commands(tmp_path):
    shim = tmp_path / "tool.cmd"
    shim.write_text("@echo off\r\n")
    server = hub(tmp_path, {"shim": {"command": str(shim), "args": ["a & calc"]}})
    with pytest.raises(RuntimeFault, match="cmd.exe"):
        mcp(server, action="call", server="shim", tool="x")


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe runs .cmd shims on Windows only")
def test_a_cmd_shim_whose_path_holds_cmd_syntax_is_refused(tmp_path):
    # cmd.exe would run what follows the & in the folder's name as a command of its own.
    shim = tmp_path / "R&D" / "tool.cmd"
    shim.parent.mkdir()
    shim.write_text("@echo off\r\n")
    server = hub(tmp_path, {"shim": {"command": str(shim)}})
    with pytest.raises(RuntimeFault, match="in its path"):
        mcp(server, action="call", server="shim", tool="x")


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe runs .cmd shims on Windows only")
def test_a_cmd_shim_named_with_a_trailing_space_is_checked_too(tmp_path):
    # Windows drops the space and runs the shim through cmd.exe all the same.
    shim = tmp_path / "tool.cmd"
    shim.write_text("@echo off\r\n")
    server = hub(tmp_path, {"shim": {"command": str(shim) + " ", "args": ["a & calc"]}})
    with pytest.raises(RuntimeFault, match="cmd.exe"):
        mcp(server, action="call", server="shim", tool="x")


def direct(lf, request_id, **arguments):
    return lf.handle({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                          "params": {"name": "mcp", "arguments": arguments}})


def test_images_come_back_as_image_content_after_the_text_on_direct_calls(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    content = direct(server, 1, action="call", server="fake", tool="screenshot")["result"]["content"]
    assert json.loads(content[0]["text"])["content"] == ["took it"]
    assert content[1]["type"] == "image" and content[1]["mimeType"] == "image/png"
    assert content[1]["data"].startswith("iVBORw0KGgo")


def test_a_big_image_is_shrunk_like_a_read_one(tmp_path):
    pytest.importorskip("PIL")
    server = hub(tmp_path, {"fake": fake()})
    content = direct(server, 1, action="call", server="fake", tool="screenshot",
                     arguments={"size": 1_600_000})["result"]["content"]
    body = json.loads(content[0]["text"])
    assert "scaled down" in body["note"] and body["resized"][0]["original"]["bytes"] > 1_600_000
    assert len(base64.b64decode(content[1]["data"])) <= 1_500_000


def test_one_reply_carries_at_most_1_5_mb_of_images(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    content = direct(server, 1, action="call", server="fake", tool="screenshot",
                     arguments={"size": 600_000, "count": 3})["result"]["content"]
    body = json.loads(content[0]["text"])
    assert [block["type"] for block in content] == ["text", "image", "image"]
    assert body["images"] == 2 and "1 more image(s) left out" in body["note"]


def test_batch_and_program_leave_images_out_with_a_note(tmp_path):
    server = hub(tmp_path, {"fake": fake()})
    call = {"action": "call", "server": "fake", "tool": "screenshot"}
    result = server.call("batch", {"calls": [{"tool": "mcp", "arguments": call}]})["results"][0]["result"]
    assert result["success"] is True and "_image" not in result and "mcp call directly" in result["note"]
    body = server.call("program", {"code": f"return lf.mcp(**{call!r})"})
    assert body["ok"] is True and "_image" not in body["value"] and "mcp call directly" in body["value"]["note"]


def test_a_timeout_cancels_the_request_downstream(tmp_path):
    log = tmp_path / "fake.log"
    server = hub(tmp_path, {"fake": fake(env={"FAKE_LOG": str(log)})})
    # Started first: the timeout also covers a start, and this test is about a request in flight.
    mcp(server, action="call", server="fake", tool="whoami")
    started = time.monotonic()
    slow = mcp(server, action="call", server="fake", tool="slow", arguments={"seconds": 5}, timeout_seconds=0.5)
    assert slow["success"] is False and slow["error_type"] == "timeout" and time.monotonic() - started < 4
    assert until(lambda: "notifications/cancelled" in log.read_text())


def test_cancelling_the_localforge_call_cancels_downstream(tmp_path):
    import threading
    log = tmp_path / "fake.log"
    server = hub(tmp_path, {"fake": fake(env={"FAKE_LOG": str(log)})})
    mcp(server, action="call", server="fake", tool="whoami")
    replies = []
    worker = threading.Thread(target=lambda: replies.append(
        direct(server, 7, action="call", server="fake", tool="slow", arguments={"seconds": 5})))
    worker.start()
    assert until(lambda: log.exists() and log.read_text().count("tools/call") == 2)
    server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}})
    worker.join(5)
    assert replies == [None]
    assert until(lambda: "notifications/cancelled" in log.read_text())


def test_a_slow_start_ends_at_the_call_timeout(tmp_path):
    server = hub(tmp_path, {"fake": fake(env={"FAKE_HANG_START": "1"})})
    started = time.monotonic()
    slow = mcp(server, action="call", server="fake", tool="echo", timeout_seconds=1)
    assert slow["error_type"] == "timeout" and "still starting" in slow["error"]
    assert time.monotonic() - started < 4


def test_starting_a_stdio_server_needs_a_mode_that_runs_commands(tmp_path):
    server = hub(tmp_path, {"fake": fake()}, mode="WORKSPACE")
    with pytest.raises(RuntimeFault, match="does not allow process execution"):
        mcp(server, action="call", server="fake", tool="echo")


def test_tool_lists_are_cached_on_disk_so_search_needs_no_start(tmp_path):
    first = hub(tmp_path, {"fake": fake()})
    mcp(first, action="search", query="echo")
    first.cleanup()
    second = hub(tmp_path, {"fake": fake()})
    assert mcp(second, action="search", query="echo")["hits"][0]["tool"] == "echo"
    assert entry(second, "fake")["state"] == "stopped" and entry(second, "fake")["tools"] == 13


def test_the_call_log_names_the_server(tmp_path):
    server = hub(tmp_path, {"fake": fake()}, call_log=str(tmp_path / "calls.jsonl"))
    mcp(server, action="call", server="fake", tool="echo")
    line = json.loads((tmp_path / "calls.jsonl").read_text().splitlines()[-1])
    assert (line["tool"], line["action"], line["server"]) == ("mcp", "call", "fake")


def test_call_log_errors_logs_what_a_failed_mcp_call_got(tmp_path):
    log = tmp_path / "calls.jsonl"
    server = hub(tmp_path, {"fake": fake()}, call_log=str(log), call_log_errors=True)
    mcp(server, action="call", server="fake", tool="fail")
    mcp(server, action="call", server="fake", tool="fail", arguments={"json": True})
    mcp(server, action="call", server="fake", tool="fail", arguments={"empty": True})
    ended = mcp(server, action="call", server="fake", tool="crash")
    failed, data, empty, crashed = [json.loads(line) for line in log.read_text().splitlines()]
    # The tool's own error text, and for a call that got no result its kind and message: both logged "None (exit None): ".
    assert failed["error"] == "it broke"
    assert data["error"] == '{"why": "it broke"}'  # an error result that is one JSON object: that object
    assert empty["error"] == "an error result with no text"
    assert ended["success"] is False and crashed["error"] == " ".join(f"{ended['error_type']}: {ended['error']}".split())[:200]
