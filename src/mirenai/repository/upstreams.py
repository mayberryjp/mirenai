"""Persistence for upstream resolvers."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from mirenai.db import session_scope
from mirenai.domain.state import UpstreamServer
from mirenai.repository.models import Upstream


def _to_dict(upstream: Upstream) -> dict[str, Any]:
    return {
        "id": upstream.id,
        "name": upstream.name,
        "address": upstream.address,
        "port": upstream.port,
        "protocol": upstream.protocol,
        "use_tls": upstream.use_tls,
        "tls_server_name": upstream.tls_server_name,
        "enabled": upstream.enabled,
        "priority": upstream.priority,
        "created_at": upstream.created_at.isoformat(),
        "updated_at": upstream.updated_at.isoformat(),
    }


def list_upstreams(limit: int | None = None, offset: int = 0) -> list[dict[str, Any]]:
    stmt = select(Upstream).order_by(Upstream.priority, Upstream.id)
    if limit is not None:
        stmt = stmt.limit(limit)
    if offset:
        stmt = stmt.offset(offset)
    with session_scope() as session:
        rows = session.scalars(stmt).all()
        return [_to_dict(row) for row in rows]


def count_upstreams() -> int:
    with session_scope() as session:
        return len(session.scalars(select(Upstream.id)).all())


def get_upstream(upstream_id: int) -> dict[str, Any] | None:
    with session_scope() as session:
        upstream = session.get(Upstream, upstream_id)
        return _to_dict(upstream) if upstream is not None else None


def create_upstream(data: dict[str, Any]) -> dict[str, Any]:
    with session_scope() as session:
        upstream = Upstream(
            name=data.get("name"),
            address=data["address"],
            port=data.get("port", 53),
            protocol=data.get("protocol", "udp"),
            use_tls=data.get("use_tls", False),
            tls_server_name=data.get("tls_server_name"),
            enabled=data.get("enabled", True),
            priority=data.get("priority", 100),
        )
        session.add(upstream)
        session.flush()
        return _to_dict(upstream)


def update_upstream(upstream_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
    with session_scope() as session:
        upstream = session.get(Upstream, upstream_id)
        if upstream is None:
            return None
        for field in (
            "name", "address", "port", "protocol", "enabled", "priority",
            "use_tls", "tls_server_name",
        ):
            if field in data:
                setattr(upstream, field, data[field])
        session.flush()
        return _to_dict(upstream)


def delete_upstream(upstream_id: int) -> bool:
    with session_scope() as session:
        upstream = session.get(Upstream, upstream_id)
        if upstream is None:
            return False
        session.delete(upstream)
        return True


def load_upstreams() -> list[UpstreamServer]:
    """Return enabled upstreams (highest priority first) for the DNS server."""
    stmt = (
        select(Upstream)
        .where(Upstream.enabled.is_(True))
        .order_by(Upstream.priority, Upstream.id)
    )
    with session_scope() as session:
        rows = session.scalars(stmt).all()
        return [
            UpstreamServer(
                address=row.address,
                port=row.port,
                protocol=row.protocol,
                priority=row.priority,
                use_tls=row.use_tls,
                tls_server_name=row.tls_server_name,
            )
            for row in rows
        ]


def ensure_default_upstream() -> None:
    """Seed a single default upstream (Google 8.8.8.8) when none exist.

    Lets a fresh install forward queries out of the box. Idempotent: skipped once
    any upstream is configured.
    """
    with session_scope() as session:
        if session.scalars(select(Upstream.id)).first() is not None:
            return
        session.add(Upstream(name="Google Public DNS", address="8.8.8.8", port=53, protocol="udp"))
