"""Language servers wired into LocalForge: config, the lsp tool, edit checks, read warm-up, change notices."""
import json
from pathlib import Path

import pytest
from agent_runtime.config import Config
from agent_runtime.server import Server
from test_runtime import make


def load(tmp_path, **keys):
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({"workspace_root": str(tmp_path), **keys}))
    return Config.load(str(cfg_file))


@pytest.mark.parametrize("keys, message", [
    ({"lsp": "yes"}, "lsp must be true or false"),
    ({"lsp_check_edits": 1}, "lsp_check_edits must be true or false"),
    ({"lsp_languages": "python"}, "lsp_languages must be a list of: python, typescript, csharp"),
    ({"lsp_languages": ["go"]}, "lsp_languages must be a list of: python, typescript, csharp"),
    ({"lsp_languages": ["csharp"]}, 'csharp needs its repos in lsp_opt_in'),
    ({"lsp_overrides": {"python": ""}}, "lsp_overrides must map a language"),
    ({"lsp_overrides": {"go": "x"}}, "lsp_overrides must map a language"),
    ({"lsp_tsserver": ""}, "lsp_tsserver must be a tsserver.js path or null"),
    ({"lsp_opt_in": {"csharp": "C:/repo"}}, "lsp_opt_in must map a language to a list of folders"),
    ({"lsp_idle_timeout": {"python": 0}}, "lsp_idle_timeout must map a language to a positive number of seconds"),
    ({"lsp_edit_wait": {"python": True}}, "lsp_edit_wait must map a language to a positive number of seconds"),
    ({"lsp_edit_wait": {"go": 2}}, "lsp_edit_wait must map a language to a positive number of seconds"),
    ({"lsp_max_open": 0}, "lsp_max_open must be positive"),
])
def test_config_refuses_bad_lsp_keys(tmp_path, keys, message):
    with pytest.raises(ValueError, match=message):
        load(tmp_path, **keys)


def test_config_lsp_defaults_and_expanded_paths(tmp_path):
    cfg = load(tmp_path)
    assert (cfg.lsp, cfg.lsp_languages, cfg.lsp_overrides, cfg.lsp_tsserver, cfg.lsp_opt_in, cfg.lsp_idle_timeout,
            cfg.lsp_edit_wait, cfg.lsp_max_open, cfg.lsp_check_edits) == (
        True, ["python", "typescript"], {}, None, {}, {}, {}, 200, True)
    cfg = load(tmp_path, lsp_languages=["python", "csharp"], lsp_opt_in={"csharp": ["~/repo"]},
               lsp_overrides={"python": "~/bp.exe"}, lsp_tsserver="~/tsserver.js", lsp_edit_wait={"python": 4.5})
    home = Path("~").expanduser()
    assert cfg.lsp_opt_in == {"csharp": [str(home / "repo")]} and cfg.lsp_overrides == {"python": str(home / "bp.exe")}
    assert cfg.lsp_tsserver == str(home / "tsserver.js") and cfg.lsp_edit_wait == {"python": 4.5}


def test_tests_build_servers_with_lsp_off(tmp_path):
    assert make(tmp_path).cfg.lsp is False
    assert make(tmp_path, lsp=True).cfg.lsp is False  # only the lsp mark turns it on
    assert Server(Config(str(tmp_path))).cfg.lsp is False


@pytest.mark.lsp
def test_a_test_marked_lsp_may_turn_it_on(tmp_path):
    assert make(tmp_path).cfg.lsp is False
    assert make(tmp_path, lsp=True).cfg.lsp is True
