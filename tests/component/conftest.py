import pytest

from custom_components.house_energy.engine import Engine


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def recorder(monkeypatch):
    """Fake recorder: hourly statistics and the pool pump's state history."""
    data: dict = {"stats": {}, "changes": []}

    async def statistics(self, start, end, ids):
        return {i: data["stats"].get(i, []) for i in ids}

    async def state_changes(self, entity_id, start, end):
        return data["changes"]

    monkeypatch.setattr(Engine, "statistics", statistics)
    monkeypatch.setattr(Engine, "state_changes", state_changes)
    return data
