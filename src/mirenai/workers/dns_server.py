"""DNS server process.

Runs the screening resolver over both UDP and TCP, backed by an in-memory
policy/upstream/settings snapshot that refreshes on a background timer and an
aggregating query-log buffer. Started by supervisord as its own program.
"""

from __future__ import annotations

import socket
import struct
import threading
import time
from collections.abc import Callable
from typing import Any

from dnslib import DNSError, RCODE
from dnslib.server import BaseResolver, DNSHandler, DNSServer

from mirenai.config import settings
from mirenai.domain.cache import TTLCache
from mirenai.domain.cacheoutcome import CacheOutcomeBuffer
from mirenai.domain.cacheview import build_cache_snapshot
from mirenai.domain.clientrequests import ClientRequestBuffer
from mirenai.domain.clientstats import ClientStatsBuffer
from mirenai.domain.foreignclients import ForeignClientBuffer
from mirenai.domain.hosts import HostTracker
from mirenai.domain.notifications import NotificationBuffer
from mirenai.domain.querybuffer import QueryBuffer
from mirenai.domain.queryevents import QueryEventBuffer
from mirenai.domain.resolver import DnsResolver
from mirenai.domain.state import RuntimeState
from mirenai.domain.uncacheable import UncacheableBuffer
from mirenai.domain.upstream_probe import ProbeError, probe_upstream
from mirenai.domain.upstreamstats import UpstreamRttBuffer
from mirenai.integrations.sando import sync_host_from_sando
from mirenai.logging import configure_logging, get_logger
from mirenai.repository.blocklists import load_blocklist_domains
from mirenai.repository.cache_control import get_cache_flush_request
from mirenai.repository.cache_entries import record_cache_entries
from mirenai.repository.cache_outcome import record_cache_outcomes
from mirenai.repository.client_requests import materialize_new_domains, record_client_requests
from mirenai.repository.client_stats import record_client_stats
from mirenai.repository.foreign_clients import record_foreign_clients
from mirenai.repository.hosts import load_blocklist_excluded, load_known_hosts, record_hosts
from mirenai.repository.local_zones import load_local_records
from mirenai.repository.notifications import record_observations, seed_seen_domains
from mirenai.repository.policies import ensure_client_policy, load_rules
from mirenai.repository.query_events import record_query_events
from mirenai.repository.query_log import record_queries
from mirenai.repository.runtime_stats import record_runtime_stats
from mirenai.repository.settings import load_runtime_settings
from mirenai.repository.trusted_networks import load_trusted_networks
from mirenai.repository.uncacheable import record_uncacheable
from mirenai.repository.upstream_stats import record_upstream_rtt
from mirenai.repository.upstreams import load_upstreams
from mirenai.workers.notifications import NotificationWorker

log = get_logger("dns.server")

_DB_RETRY_SECONDS = 3
_STATS_FLUSH_SECONDS = 3600
_NEW_DOMAIN_MATERIALIZE_SECONDS = 3600
_CACHE_SNAPSHOT_SECONDS = 30


def _run_new_domain_materializer(stop: threading.Event) -> None:
    """Rebuild the dense new-domain hourly series immediately, then every hour."""
    while True:
        try:
            materialize_new_domains()
        except Exception:
            log.exception("new-domain materialize failed")
        if stop.wait(_NEW_DOMAIN_MATERIALIZE_SECONDS):
            return


def _runtime_snapshot(cache: TTLCache[bytes], state: RuntimeState) -> dict[str, int]:
    """Sample the current point-in-time runtime gauges."""
    return {
        "cache_size": len(cache),
        "cache_capacity": cache.capacity,
        "blocklist_domains": len(state.blocklist),
        "local_records": len(state.local_records),
        "upstreams": len(state.upstreams),
        "policies": len(state.policies),
    }


def _run_runtime_stats(
    cache: TTLCache[bytes], state: RuntimeState, interval: int, stop: threading.Event
) -> None:
    """Flush the runtime-gauge snapshot immediately, then every ``interval`` seconds."""
    while True:
        try:
            record_runtime_stats(_runtime_snapshot(cache, state))
        except Exception:
            log.exception("runtime stats flush failed")
        if stop.wait(interval):
            return


def _run_cache_snapshot(cache: TTLCache[bytes], interval: int, stop: threading.Event) -> None:
    """Mirror the in-memory cache to the DB immediately, then every ``interval`` seconds."""
    while True:
        try:
            record_cache_entries(build_cache_snapshot(cache))
        except Exception:
            log.exception("cache snapshot flush failed")
        if stop.wait(interval):
            return


def _probe_rtt_gaps(state: RuntimeState, rtt: UpstreamRttBuffer) -> None:
    """Backfill one synthetic RTT sample for upstreams with no measurement this hour.

    Runs just before each RTT flush. Organic forwards only sample an upstream on a
    cache miss, so under heavy caching an hour can pass with no data point. Rather
    than probe everything on a fixed timer (which drowns the real samples), this
    contacts only the upstreams still missing from the current hour's bucket, at most
    once each per hour -- a failed attempt counts too, so an unreachable upstream is
    not retried on every flush.
    """
    targets = rtt.uncovered([server.address for server in state.upstreams])
    if not targets:
        return
    by_address = {server.address: server for server in state.upstreams}
    timeout = state.settings.forward_timeout
    for address in targets:
        rtt.mark_probed(address)
        try:
            rtt_ms = probe_upstream(by_address[address], timeout)
        except ProbeError as exc:
            log.debug("upstream probe failed for %s: %s", address, exc)
            continue
        rtt.add(address, rtt_ms)


def _run_cache_flusher(cache: TTLCache[bytes], interval: int, stop: threading.Event) -> None:
    """Clear the DNS cache whenever the API records a newer flush request."""
    try:
        last_seen = get_cache_flush_request()
    except Exception:
        last_seen = None
    while not stop.wait(interval):
        try:
            requested = get_cache_flush_request()
        except Exception:
            log.exception("cache flush poll failed")
            continue
        if requested is not None and requested != last_seen:
            cache.clear()
            last_seen = requested
            log.info("cache cleared (flush requested at %s)", requested)


class ScreeningResolver(BaseResolver):  # type: ignore[misc]  # dnslib is untyped
    def __init__(self, core: DnsResolver, hosts: HostTracker) -> None:
        self._core = core
        self._hosts = hosts

    def is_trusted(self, client_ip: str) -> bool:
        return self._core.is_trusted(client_ip)

    def record_foreign(self, client_ip: str) -> None:
        self._core.record_foreign(client_ip)

    def resolve(self, request: Any, handler: Any) -> Any:
        client_ip = handler.client_address[0]
        self._hosts.record(client_ip)
        try:
            return self._core.handle(request, client_ip)
        except Exception:
            log.exception("failed to resolve query from %s", client_ip)
            reply = request.reply()
            reply.header.rcode = RCODE.SERVFAIL
            return reply


class ScreeningDNSHandler(DNSHandler):  # type: ignore[misc]  # dnslib is untyped
    """Drop queries from untrusted source networks before any parse or reply.

    The trust check runs at the very start of request handling (UDP and TCP), so a
    foreign client's packet is counted and discarded without being decoded,
    answered, or recorded as a known host.
    """

    def handle(self) -> None:
        resolver = self.server.resolver
        client_ip = self.client_address[0]
        if not resolver.is_trusted(client_ip):
            resolver.record_foreign(client_ip)
            return
        if self.server.socket_type != socket.SOCK_STREAM:
            super().handle()
            return

        self.protocol = "tcp"
        try:
            prefix = self._read_exact(2)
            if prefix is None:
                self.server.logger.log_error(self, "Request Truncated")
                return
            length = struct.unpack("!H", prefix)[0]
            data = self._read_exact(length)
            if data is None:
                self.server.logger.log_error(self, "Request Truncated")
                return
            self.server.logger.log_recv(self, data)
            reply = self.get_reply(data)
            self.server.logger.log_send(self, reply)
            self.request.sendall(struct.pack("!H", len(reply)) + reply)
        except (DNSError, OSError) as exc:
            self.server.logger.log_error(self, exc)

    def _read_exact(self, length: int) -> bytes | None:
        data = bytearray()
        while len(data) < length:
            chunk = self.request.recv(length - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)


def _build_state() -> RuntimeState:
    """Load initial state, retrying until the database schema is ready."""
    while True:
        try:
            return RuntimeState(
                load_settings=load_runtime_settings,
                load_policies=load_rules,
                load_upstreams=load_upstreams,
                load_blocklist=load_blocklist_domains,
                load_blocklist_excluded=load_blocklist_excluded,
                load_trusted_networks=load_trusted_networks,
                load_local_records=load_local_records,
            )
        except Exception:
            log.warning("database not ready; retrying in %ds", _DB_RETRY_SECONDS)
            time.sleep(_DB_RETRY_SECONDS)


def _make_on_discover(state: RuntimeState) -> Callable[[set[str]], None]:
    """Return a callback run when new clients are first seen.

    For each new client it seeds an explicit wildcard policy replicating the
    current site default and syncs the host's name/icon from Sando (if enabled).
    """

    def _on_discover(ips: set[str]) -> None:
        action = state.settings.default_action
        for ip in ips:
            try:
                ensure_client_policy(ip, action)
            except Exception:
                log.exception("failed to seed policy for new client %s", ip)
            try:
                sync_host_from_sando(ip)
            except Exception:
                log.exception("failed to sync new client %s from sando", ip)

    return _on_discover


def main() -> None:
    configure_logging(settings.log_level)

    state = _build_state()
    seed_seen_domains()
    runtime = state.settings
    cache: TTLCache[bytes] = TTLCache(runtime.cache_max_entries)
    buffer = QueryBuffer(flush=record_queries, flush_seconds=runtime.query_flush_seconds)
    stats = ClientStatsBuffer(flush=record_client_stats, flush_seconds=_STATS_FLUSH_SECONDS)
    requests = ClientRequestBuffer(
        flush=record_client_requests, flush_seconds=runtime.query_flush_seconds
    )
    rtt = UpstreamRttBuffer(
        flush=record_upstream_rtt,
        flush_seconds=runtime.query_flush_seconds,
        before_flush=lambda: _probe_rtt_gaps(state, rtt),
    )
    events = QueryEventBuffer(
        flush=record_query_events, flush_seconds=runtime.query_flush_seconds
    )
    foreign = ForeignClientBuffer(
        flush=record_foreign_clients, flush_seconds=runtime.query_flush_seconds
    )
    uncached = UncacheableBuffer(
        flush=record_uncacheable, flush_seconds=runtime.query_flush_seconds
    )
    outcomes = CacheOutcomeBuffer(
        flush=record_cache_outcomes, flush_seconds=runtime.query_flush_seconds
    )
    hosts = HostTracker(
        flush=record_hosts,
        load=load_known_hosts,
        flush_seconds=runtime.query_flush_seconds,
        refresh_seconds=runtime.refresh_seconds,
        on_discover=_make_on_discover(state),
    )
    notifications = NotificationBuffer(flush=record_observations)
    notification_worker = NotificationWorker(notifications)
    core = DnsResolver(
        state, cache, buffer, stats, requests, rtt, events, foreign, uncached, outcomes,
        notifications,
    )
    resolver = ScreeningResolver(core, hosts)

    udp_server = DNSServer(
        resolver,
        port=settings.dns_port,
        address=settings.dns_listen_address,
        tcp=False,
        handler=ScreeningDNSHandler,
    )
    tcp_server = DNSServer(
        resolver,
        port=settings.dns_port,
        address=settings.dns_listen_address,
        tcp=True,
        handler=ScreeningDNSHandler,
    )

    state.start_refresh()
    buffer.start()
    stats.start()
    requests.start()
    rtt.start()
    events.start()
    foreign.start()
    uncached.start()
    outcomes.start()
    hosts.start()
    notification_worker.start()
    materialize_stop = threading.Event()
    threading.Thread(
        target=_run_new_domain_materializer,
        args=(materialize_stop,),
        name="new-domain-materializer",
        daemon=True,
    ).start()
    runtime_stats_stop = threading.Event()
    threading.Thread(
        target=_run_runtime_stats,
        args=(cache, state, runtime.query_flush_seconds, runtime_stats_stop),
        name="runtime-stats",
        daemon=True,
    ).start()
    cache_flush_stop = threading.Event()
    threading.Thread(
        target=_run_cache_flusher,
        args=(cache, runtime.refresh_seconds, cache_flush_stop),
        name="cache-flusher",
        daemon=True,
    ).start()
    cache_snapshot_stop = threading.Event()
    threading.Thread(
        target=_run_cache_snapshot,
        args=(cache, _CACHE_SNAPSHOT_SECONDS, cache_snapshot_stop),
        name="cache-snapshot",
        daemon=True,
    ).start()
    udp_server.start_thread()
    tcp_server.start_thread()
    log.info(
        "dns server listening on %s:%s (udp+tcp)",
        settings.dns_listen_address,
        settings.dns_port,
    )

    stop = threading.Event()
    try:
        while not stop.wait(3600):
            pass
    except KeyboardInterrupt:
        log.info("shutting down dns server")
    finally:
        udp_server.stop()
        tcp_server.stop()
        state.stop()
        notification_worker.stop()
        buffer.stop()
        stats.stop()
        requests.stop()
        rtt.stop()
        events.stop()
        foreign.stop()
        uncached.stop()
        outcomes.stop()
        hosts.stop()
        materialize_stop.set()
        runtime_stats_stop.set()
        cache_flush_stop.set()
        cache_snapshot_stop.set()


if __name__ == "__main__":
    main()
