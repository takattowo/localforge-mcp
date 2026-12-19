import pytest
from agent_runtime import checkpoints
from agent_runtime.server import Server


def pytest_configure(config):
    config.addinivalue_line("markers", "lsp: the test may turn language servers on (lsp=True)")


@pytest.fixture(autouse=True)
def _checkpoints_in_a_temp_folder(tmp_path_factory, monkeypatch):
    # A server built from a bare Config would otherwise back up edits into the real user folder.
    monkeypatch.setattr(checkpoints, "default_root", lambda: tmp_path_factory.mktemp("ck"))


@pytest.fixture(autouse=True)
def _no_language_servers(request, monkeypatch):
    # lsp is on by default, and an edit of a .py file would start a real basedpyright found on PATH.
    if request.node.get_closest_marker("lsp"):
        return
    init = Server.__init__

    def off(self, cfg):
        cfg.lsp = False
        init(self, cfg)
    monkeypatch.setattr(Server, "__init__", off)
