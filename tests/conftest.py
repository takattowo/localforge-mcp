import pytest
from agent_runtime import checkpoints


@pytest.fixture(autouse=True)
def _checkpoints_in_a_temp_folder(tmp_path_factory, monkeypatch):
    # A server built from a bare Config would otherwise back up edits into the real user folder.
    monkeypatch.setattr(checkpoints, "default_root", lambda: tmp_path_factory.mktemp("ck"))
