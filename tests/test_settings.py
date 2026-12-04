import pytest
from webtest import TestApp

from mirenai import config, db
from mirenai.repository import settings


@pytest.fixture()
def temp_config_db(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config.settings, "config_database_url", f"sqlite:///{tmp_path / 'config.db'}")
    db.create_all_schemas()


def test_negative_cache_ttl_settings_persist(client: TestApp, temp_config_db: None) -> None:
    assert client.get("/settings").json["settings"]["negative_cache_ttl"] == 3600
    for ttl in (120, 0, 2147483647):
        response = client.put_json("/settings", {"negative_cache_ttl": ttl})
        assert response.json["status"] == "ok"
        assert response.json["settings"]["negative_cache_ttl"] == ttl
        client.put_json("/settings", {"cache_enabled": False})
        db.reset_engines()
        assert settings.load_runtime_settings().negative_cache_ttl == ttl
        assert client.get("/settings").json["settings"]["negative_cache_ttl"] == ttl


@pytest.mark.parametrize("value", [-1, 2147483648, None, "invalid", 1.5])
def test_invalid_negative_cache_ttl_rejected_atomically(
    client: TestApp, temp_config_db: None, value: object
) -> None:
    response = client.put_json(
        "/settings", {"negative_cache_ttl": value, "cache_enabled": False}, status=422
    )
    assert response.json["code"] == "validation_error"
    effective = settings.load_runtime_settings()
    assert effective.negative_cache_ttl == 3600
    assert effective.cache_enabled is True
