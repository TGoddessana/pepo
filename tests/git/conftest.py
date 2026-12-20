import pytest

from tests.git.helpers import isolate_git


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
