import pytest


@pytest.fixture(autouse=True)
def isolate_web_patrol_state(tmp_path, monkeypatch):
    monkeypatch.setenv('PROFIT_PATROL_OUTPUT_DIR', str(tmp_path/'daily-patrol'))
