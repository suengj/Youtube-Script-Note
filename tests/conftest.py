"""Keep the writer's durable journal confined to each offline test's scratch directory."""
import pytest


@pytest.fixture(autouse=True)
def isolated_creation_journal(tmp_path, monkeypatch):
    monkeypatch.setenv('P03_CREATE_JOURNAL_DIR', str(tmp_path / 'creation-journal'))
