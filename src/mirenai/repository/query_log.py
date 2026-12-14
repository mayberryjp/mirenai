"""Persistence for the per-client query log.

Rows are aggregated in memory by the DNS server and flushed here in batches.
Each flush upserts on ``(client, domain, qtype)``: on conflict the stored count
is incremented and ``last_seen`` / ``last_action`` are refreshed.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import ColumnElement, CursorResult, delete, func, or_, select, tuple_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from mirenai.db import session_scope
from mirenai.domain.querybuffer import QueryAgg
from mirenai.repository.models import ClientRequest, PolicyDeniedQuery, QueryLog

# SQLite caps host parameters per statement; chunk domain IN() lookups to stay under it.
_DOMAIN_CHUNK = 500
_PAIR_CHUNK = 400


def _to_dict(row: QueryLog) -> dict[str, Any]:
    return {
        "id": row.id,
        "client": row.client,
        "domain": row.domain,
        "qtype": row.qtype,
        "count": row.count,
        "last_action": row.last_action,
        "last_response": row.last_response,
        "first_seen": row.first_seen.isoformat(),
        "last_seen": row.last_seen.isoformat(),
    }


def record_queries(rows: list[QueryAgg]) -> None:
    if not rows:
        return
    with session_scope() as session:
        for row in rows:
            stmt = sqlite_insert(QueryLog).values(
                client=row.client,
                domain=row.domain,
                qtype=row.qtype,
                count=row.count,
                last_action=row.last_action,
                last_response=row.last_response,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["client", "domain", "qtype"],
                set_={
                    "count": QueryLog.count + stmt.excluded.count,
                    "last_action": stmt.excluded.last_action,
                    "last_response": stmt.excluded.last_response,
                    "last_seen": func.datetime("now", "localtime"),
                },
            )
            session.execute(stmt)
            if row.denied_count:
                if row.denied_first_seen is None or row.denied_last_seen is None:
                    raise ValueError("policy-denied aggregates require first/last denial timestamps")
                denied_stmt = sqlite_insert(PolicyDeniedQuery).values(
                    client=row.client, domain=row.domain, qtype=row.qtype,
                    count=row.denied_count,
                    first_seen=row.denied_first_seen, last_seen=row.denied_last_seen,
                )
                session.execute(
                    denied_stmt.on_conflict_do_update(
                        index_elements=["client", "domain", "qtype"],
                        set_={
                            "count": PolicyDeniedQuery.count + denied_stmt.excluded.count,
                            "first_seen": func.min(
                                PolicyDeniedQuery.first_seen, denied_stmt.excluded.first_seen
                            ),
                            "last_seen": func.max(
                                PolicyDeniedQuery.last_seen, denied_stmt.excluded.last_seen
                            ),
                        },
                    )
                )


def _escape_like(value: str) -> str:
    """Escape LIKE wildcards so user input matches literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_filter(search: str | None) -> ColumnElement[bool] | None:
    if not search:
        return None
    term = f"%{_escape_like(search)}%"
    return or_(
        QueryLog.client.ilike(term, escape="\\"),
        QueryLog.domain.ilike(term, escape="\\"),
    )


def _filters(search: str | None, client: str | None) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if client:
        conditions.append(QueryLog.client == client)
    search_condition = _search_filter(search)
    if search_condition is not None:
        conditions.append(search_condition)
    return conditions


def list_queries(
    limit: int | None = None,
    offset: int = 0,
    search: str | None = None,
    client: str | None = None,
) -> list[dict[str, Any]]:
    stmt = select(QueryLog).order_by(QueryLog.last_seen.desc(), QueryLog.id)
    for condition in _filters(search, client):
        stmt = stmt.where(condition)
    if limit is not None:
        stmt = stmt.limit(limit)
    if offset:
        stmt = stmt.offset(offset)
    with session_scope() as session:
        rows = session.scalars(stmt).all()
        # Retained history lives in stats.db, so merge it after reading the query-log page.
        pairs = list(dict.fromkeys((row.client, row.domain) for row in rows))
        history: dict[tuple[str, str], str] = {}
        for start in range(0, len(pairs), _PAIR_CHUNK):
            history_stmt = (
                select(
                    ClientRequest.client, ClientRequest.domain,
                    func.min(ClientRequest.first_seen),
                )
                .where(tuple_(ClientRequest.client, ClientRequest.domain).in_(
                    pairs[start : start + _PAIR_CHUNK]
                ))
                .group_by(ClientRequest.client, ClientRequest.domain)
            )
            for ip, domain, first_seen in session.execute(history_stmt):
                history[(ip, domain)] = first_seen.isoformat()
        result = []
        for row in rows:
            data = _to_dict(row)
            data["domain_first_seen"] = history.get((row.client, row.domain))
            result.append(data)
        return result


def count_queries(search: str | None = None, client: str | None = None) -> int:
    stmt = select(QueryLog.id)
    for condition in _filters(search, client):
        stmt = stmt.where(condition)
    with session_scope() as session:
        return len(session.scalars(stmt).all())


def reset_queries() -> int:
    with session_scope() as session:
        # Session.execute(DELETE) is typed Result but returns CursorResult at runtime.
        result = cast(CursorResult[Any], session.execute(delete(QueryLog)))
        session.execute(delete(PolicyDeniedQuery))
        return result.rowcount or 0


def aggregate_domain_totals(
    *, denied_only: bool = False, limit: int | None = None, client: str | None = None,
) -> list[dict[str, Any]]:
    """Aggregate the query log by domain, most-queried first.

    One row per domain: the summed ``count`` across every client and query type,
    the earliest ``first_seen`` and the latest ``last_seen``.
    ``denied_only`` selects actual denial totals rather than all-query totals.
    """
    model = PolicyDeniedQuery if denied_only else QueryLog
    total = func.sum(model.count)
    stmt = (
        select(
            model.domain,
            total.label("count"),
            func.min(model.first_seen).label("first_seen"),
            func.max(model.last_seen).label("last_seen"),
        )
        .group_by(model.domain)
        .order_by(total.desc(), model.domain)
    )
    if client is not None:
        stmt = stmt.where(model.client == client)
    if limit is not None:
        stmt = stmt.limit(limit)
    with session_scope() as session:
        rows = session.execute(stmt).all()
        return [
            {
                "domain": domain,
                "count": int(count or 0),
                "first_seen": first_seen.isoformat(),
                "last_seen": last_seen.isoformat(),
            }
            for domain, count, first_seen, last_seen in rows
        ]


def clients_for_domains(
    domains: Sequence[str], *, denied_only: bool = False, client: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Per-domain client breakdown for ``domains``, most-active client first.

    Returns a mapping from each domain to a list of ``{client, count}`` with the
    summed query ``count`` per client across query types. Domains with no rows in
    the selected log are omitted. ``denied_only`` uses actual denial counts.
    """
    if not domains:
        return {}
    model = PolicyDeniedQuery if denied_only else QueryLog
    total = func.sum(model.count)
    ordered = list(domains)
    result: dict[str, list[dict[str, Any]]] = {}
    with session_scope() as session:
        for start in range(0, len(ordered), _DOMAIN_CHUNK):
            chunk = ordered[start : start + _DOMAIN_CHUNK]
            stmt = (
                select(model.domain, model.client, total.label("count"))
                .where(model.domain.in_(chunk))
                .group_by(model.domain, model.client)
                .order_by(model.domain, total.desc(), model.client)
            )
            if client is not None:
                stmt = stmt.where(model.client == client)
            for domain, row_client, count in session.execute(stmt).all():
                result.setdefault(domain, []).append(
                    {"client": row_client, "count": int(count or 0)}
                )
    return result
