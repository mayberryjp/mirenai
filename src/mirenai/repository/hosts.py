"""Persistence for the local hosts seen by the DNS server.

Every query's source IP is recorded in a dedicated ``localhosts.db`` database.
Per-IP counts are aggregated in memory by the DNS server and flushed here in
batches: each flush upserts on ``ip``, incrementing ``query_count`` and
refreshing ``last_seen`` (``first_seen`` is set once on insert).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from mirenai.db import hosts_session_scope, session_scope
from mirenai.repository.client_stats import sum_total_by_client
from mirenai.repository.models import (
    ClientHourlyStat,
    ClientRequest,
    DomainNotification,
    Host,
    Policy,
    PolicyDeniedQuery,
    QueryLog,
)


def _to_dict(host: Host) -> dict[str, Any]:
    return {
        "id": host.id,
        "ip": host.ip,
        "device_name": host.device_name,
        "icon": host.icon,
        "mac_address": host.mac_address,
        "excluded_from_blocklist": host.excluded_from_blocklist,
        "flag_new_domains": host.flag_new_domains,
        "new_domain_monitoring": host.flag_new_domains,
        "query_count": host.query_count,
        "first_seen": host.first_seen.isoformat(),
        "last_seen": host.last_seen.isoformat(),
    }


def _attach_recent_totals(hosts: list[dict[str, Any]]) -> None:
    """Add each host's trailing-500h query total, summed from ``client_hourly_stats``."""
    if not hosts:
        return
    totals = sum_total_by_client([host["ip"] for host in hosts])
    for host in hosts:
        host["500h_queries"] = totals.get(host["ip"], 0)


def load_known_hosts() -> set[str]:
    with hosts_session_scope() as session:
        return set(session.scalars(select(Host.ip)).all())


def load_device_name(ip: str) -> str | None:
    with hosts_session_scope() as session:
        return session.scalar(select(Host.device_name).where(Host.ip == ip))


def load_blocklist_excluded() -> frozenset[str]:
    """IPs whose queries bypass the blocklist (``excluded_from_blocklist`` is set)."""
    stmt = select(Host.ip).where(Host.excluded_from_blocklist.is_(True))
    with hosts_session_scope() as session:
        return frozenset(session.scalars(stmt).all())


def load_new_domain_unmonitored() -> frozenset[str]:
    """IPs excluded from the recent-new-domains feed (``flag_new_domains`` is cleared)."""
    stmt = select(Host.ip).where(Host.flag_new_domains.is_(False))
    with hosts_session_scope() as session:
        return frozenset(session.scalars(stmt).all())


def record_hosts(counts: dict[str, int]) -> None:
    if not counts:
        return
    with hosts_session_scope() as session:
        for ip, count in counts.items():
            stmt = sqlite_insert(Host).values(ip=ip, query_count=count)
            stmt = stmt.on_conflict_do_update(
                index_elements=["ip"],
                set_={
                    "query_count": Host.query_count + stmt.excluded.query_count,
                    "last_seen": func.datetime("now", "localtime"),
                },
            )
            session.execute(stmt)


def list_hosts(limit: int | None = None, offset: int = 0) -> list[dict[str, Any]]:
    stmt = select(Host).order_by(Host.last_seen.desc(), Host.id)
    if limit is not None:
        stmt = stmt.limit(limit)
    if offset:
        stmt = stmt.offset(offset)
    with hosts_session_scope() as session:
        rows = session.scalars(stmt).all()
        hosts = [_to_dict(row) for row in rows]
    _attach_recent_totals(hosts)
    return hosts


def count_hosts() -> int:
    with hosts_session_scope() as session:
        return len(session.scalars(select(Host.id)).all())


def get_host(host_id: int) -> dict[str, Any] | None:
    with hosts_session_scope() as session:
        host = session.get(Host, host_id)
        if host is None:
            return None
        result = _to_dict(host)
    _attach_recent_totals([result])
    return result


def update_host(host_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
    with hosts_session_scope() as session:
        host = session.get(Host, host_id)
        if host is None:
            return None
        if "device_name" in data:
            host.device_name = data["device_name"]
        if "icon" in data:
            host.icon = data["icon"]
        if data.get("excluded_from_blocklist") is not None:
            host.excluded_from_blocklist = data["excluded_from_blocklist"]
        if data.get("flag_new_domains") is not None:
            host.flag_new_domains = data["flag_new_domains"]
        if data.get("new_domain_monitoring") is not None:
            host.flag_new_domains = data["new_domain_monitoring"]
        session.flush()
        result = _to_dict(host)
    _attach_recent_totals([result])
    return result


def update_host_by_ip(ip: str, data: dict[str, Any]) -> dict[str, Any] | None:
    """Update an existing host addressed by IP (used by the Sando sync)."""
    with hosts_session_scope() as session:
        host = session.scalars(select(Host).where(Host.ip == ip)).first()
        if host is None:
            return None
        if "device_name" in data:
            host.device_name = data["device_name"]
        if "icon" in data:
            host.icon = data["icon"]
        if "mac_address" in data:
            host.mac_address = data["mac_address"]
        session.flush()
        result = _to_dict(host)
    _attach_recent_totals([result])
    return result


def delete_host(host_id: int) -> bool:
    with hosts_session_scope() as session:
        host = session.get(Host, host_id)
        if host is None:
            return False
        ip = host.ip
        session.delete(host)
    # Stats, requests, query-log and policies live in their own databases, keyed by
    # IP; the binds-routed session fans each delete out to the right engine.
    with session_scope() as session:
        session.execute(delete(ClientHourlyStat).where(ClientHourlyStat.client == ip))
        session.execute(delete(ClientRequest).where(ClientRequest.client == ip))
        session.execute(delete(DomainNotification).where(DomainNotification.client == ip))
        session.execute(delete(QueryLog).where(QueryLog.client == ip))
        session.execute(delete(PolicyDeniedQuery).where(PolicyDeniedQuery.client == ip))
        session.execute(delete(Policy).where(Policy.client == ip))
    return True
