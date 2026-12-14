from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from webtest import TestApp

from mirenai import config, db
from mirenai.api.app import create_app
from mirenai.db import session_scope
from mirenai.domain.foreignclients import ForeignClientAgg, ForeignClientBuffer
from mirenai.repository import foreign_clients as repo
from mirenai.repository.models import ForeignClient


@pytest.fixture()
def temp_config_db(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for _name in ("config", "stats", "cache", "querylog"):
        monkeypatch.setattr(
            config.settings, f"{_name}_database_url", f"sqlite:///{tmp_path / f'{_name}.db'}"
        )
    db.create_all_schemas()
    yield


def _insert(ip: str, hits: int, last_seen: datetime) -> None:
    with session_scope() as session:
        session.add(ForeignClient(ip=ip, hits=hits, first_seen=last_seen, last_seen=last_seen))


# --- buffer ---------------------------------------------------------------


def test_buffer_aggregates_hits_per_ip() -> None:
    captured: list[ForeignClientAgg] = []
    buf = ForeignClientBuffer(flush=captured.extend, flush_seconds=3600)
    buf.add("1.1.1.1")
    buf.add("1.1.1.1")
    buf.add("2.2.2.2")
    buf.flush()
    assert {row.ip: row.hits for row in captured} == {"1.1.1.1": 2, "2.2.2.2": 1}


def test_buffer_caps_distinct_ips() -> None:
    captured: list[ForeignClientAgg] = []
    buf = ForeignClientBuffer(flush=captured.extend, flush_seconds=3600, max_clients=2)
    buf.add("1.1.1.1")
    buf.add("2.2.2.2")
    buf.add("3.3.3.3")  # dropped: cap reached and this IP is new
    buf.add("1.1.1.1")  # still counts: already tracked
    buf.flush()
    agg = {row.ip: row.hits for row in captured}
    assert agg == {"1.1.1.1": 2, "2.2.2.2": 1}
    assert "3.3.3.3" not in agg


def test_buffer_flush_empty_is_noop() -> None:
    captured: list[ForeignClientAgg] = []
    buf = ForeignClientBuffer(flush=captured.extend, flush_seconds=3600)
    buf.flush()
    assert captured == []


# --- repository -----------------------------------------------------------


def test_record_upserts_hits(temp_config_db: None) -> None:
    repo.record_foreign_clients([ForeignClientAgg(ip="9.9.9.9", hits=2)])
    repo.record_foreign_clients([ForeignClientAgg(ip="9.9.9.9", hits=3)])
    rows = repo.list_foreign_clients()
    assert len(rows) == 1
    assert rows[0]["ip"] == "9.9.9.9"
    assert rows[0]["hits"] == 5


def test_record_empty_is_noop(temp_config_db: None) -> None:
    repo.record_foreign_clients([])
    assert repo.count_foreign_clients() == 0


def test_list_orders_by_last_seen_desc(temp_config_db: None) -> None:
    now = datetime.now()
    _insert("1.1.1.1", 5, now - timedelta(minutes=5))
    _insert("2.2.2.2", 1, now - timedelta(minutes=1))
    rows = repo.list_foreign_clients()
    assert [row["ip"] for row in rows] == ["2.2.2.2", "1.1.1.1"]
    page = repo.list_foreign_clients(limit=1, offset=0)
    assert [row["ip"] for row in page] == ["2.2.2.2"]


def test_record_prunes_to_cap(temp_config_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repo, "MAX_FOREIGN_CLIENTS", 2)
    now = datetime.now()
    _insert("1.1.1.1", 1, now - timedelta(hours=3))
    _insert("2.2.2.2", 1, now - timedelta(hours=2))
    _insert("3.3.3.3", 1, now - timedelta(hours=1))
    # Inserting a newer IP triggers the prune to the 2 most recent by last_seen.
    repo.record_foreign_clients([ForeignClientAgg(ip="4.4.4.4", hits=1)])
    assert [row["ip"] for row in repo.list_foreign_clients()] == ["4.4.4.4", "3.3.3.3"]
    assert repo.count_foreign_clients() == 2


# --- route ----------------------------------------------------------------


def test_foreign_clients_route_envelope(temp_config_db: None) -> None:
    repo.record_foreign_clients([ForeignClientAgg(ip="7.7.7.7", hits=4)])
    app = TestApp(create_app())
    resp = app.get("/foreign-clients")
    assert resp.status_code == 200
    assert resp.json["status"] == "ok"
    assert resp.json["total"] == 1
    assert resp.json["foreign_clients"][0]["ip"] == "7.7.7.7"
    assert resp.json["foreign_clients"][0]["hits"] == 4


def test_foreign_clients_route_pagination(temp_config_db: None) -> None:
    now = datetime.now()
    _insert("1.1.1.1", 1, now - timedelta(minutes=3))
    _insert("2.2.2.2", 1, now - timedelta(minutes=2))
    _insert("3.3.3.3", 1, now - timedelta(minutes=1))
    app = TestApp(create_app())
    resp = app.get("/foreign-clients?limit=2&offset=0")
    assert resp.json["total"] == 3
    assert [row["ip"] for row in resp.json["foreign_clients"]] == ["3.3.3.3", "2.2.2.2"]


def test_delete_foreign_client_by_id(temp_config_db: None) -> None:
    repo.record_foreign_clients([ForeignClientAgg(ip="7.7.7.7", hits=4)])
    client_id = repo.list_foreign_clients()[0]["id"]
    assert repo.delete_foreign_client(client_id) is True
    assert repo.count_foreign_clients() == 0
    # Deleting a second time (or an unknown id) reports nothing removed.
    assert repo.delete_foreign_client(client_id) is False


def test_delete_all_foreign_clients(temp_config_db: None) -> None:
    repo.record_foreign_clients(
        [ForeignClientAgg(ip="1.1.1.1", hits=1), ForeignClientAgg(ip="2.2.2.2", hits=1)]
    )
    assert repo.delete_all_foreign_clients() == 2
    assert repo.count_foreign_clients() == 0
    # Clearing an already-empty table removes nothing.
    assert repo.delete_all_foreign_clients() == 0


def test_delete_foreign_client_route(temp_config_db: None) -> None:
    repo.record_foreign_clients([ForeignClientAgg(ip="7.7.7.7", hits=4)])
    client_id = repo.list_foreign_clients()[0]["id"]
    app = TestApp(create_app())
    resp = app.delete(f"/foreign-clients/{client_id}")
    assert resp.status_code == 200
    assert resp.json == {"status": "ok", "deleted": client_id}
    assert repo.count_foreign_clients() == 0


def test_delete_foreign_client_route_not_found(temp_config_db: None) -> None:
    app = TestApp(create_app())
    resp = app.delete("/foreign-clients/999", expect_errors=True)
    assert resp.status_code == 404
    assert resp.json["status"] == "error"
    assert resp.json["code"] == "not_found"


def test_clear_foreign_clients_route(temp_config_db: None) -> None:
    repo.record_foreign_clients(
        [ForeignClientAgg(ip="1.1.1.1", hits=1), ForeignClientAgg(ip="2.2.2.2", hits=1)]
    )
    app = TestApp(create_app())
    resp = app.delete("/foreign-clients")
    assert resp.status_code == 200
    assert resp.json == {"status": "ok", "deleted": 2}
    assert repo.count_foreign_clients() == 0


def test_foreign_client_offset_without_limit(temp_config_db: None) -> None:
    now = datetime.now()
    for index in range(3):
        _insert(f'192.0.2.{index + 1}', index + 1, now + timedelta(seconds=index))
    app = TestApp(create_app())
    all_rows = app.get('/foreign-clients').json['foreign_clients']
    page = app.get('/foreign-clients?offset=1').json
    assert page['foreign_clients'] == all_rows[1:]
    assert page['total'] == 3
    assert app.get('/foreign-clients?offset=100').json['foreign_clients'] == []
    assert app.get('/foreign-clients?limit=1&offset=1').json['foreign_clients'] == all_rows[1:2]
