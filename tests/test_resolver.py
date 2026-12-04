from ipaddress import ip_address

import pytest
from dnslib import EDNS0, QTYPE, RCODE, RR, SOA, A, DNSRecord

from mirenai.domain.cache import TTLCache
from mirenai.domain.cacheoutcome import CacheOutcomeAgg, CacheOutcomeBuffer
from mirenai.domain.clientrequests import ClientRequestBuffer
from mirenai.domain.clientstats import ClientStatAgg, ClientStatsBuffer
from mirenai.domain.foreignclients import ForeignClientAgg, ForeignClientBuffer
from mirenai.domain.localzones import LocalRecord
from mirenai.domain.notifications import NotificationBuffer
from mirenai.domain.policy import PolicyRule
from mirenai.domain.querybuffer import QueryAgg, QueryBuffer
from mirenai.domain.queryevents import QueryEvent, QueryEventBuffer
from mirenai.domain.resolver import DnsResolver
from mirenai.domain.state import RuntimeSettings, RuntimeState, UpstreamServer
from mirenai.domain.uncacheable import UncacheableAgg, UncacheableBuffer
from mirenai.domain.upstreamstats import UpstreamRttAgg, UpstreamRttBuffer


def _make_resolver(
    policies: list[PolicyRule],
    settings: RuntimeSettings | None = None,
    upstreams: list[UpstreamServer] | None = None,
    blocklist: frozenset[str] | None = None,
    blocklist_excluded: frozenset[str] | None = None,
    rtt: UpstreamRttBuffer | None = None,
    events: QueryEventBuffer | None = None,
    trusted_networks: list[str] | None = None,
    local_records: list[LocalRecord] | None = None,
    stats: ClientStatsBuffer | None = None,
    buffer: QueryBuffer | None = None,
    foreign: ForeignClientBuffer | None = None,
    uncached: UncacheableBuffer | None = None,
    outcomes: CacheOutcomeBuffer | None = None,
    notifications: NotificationBuffer | None = None,
) -> DnsResolver:
    effective = settings or RuntimeSettings()
    state = RuntimeState(
        load_settings=lambda: effective,
        load_policies=lambda: policies,
        load_upstreams=lambda: upstreams or [],
        load_blocklist=lambda: blocklist or frozenset(),
        load_blocklist_excluded=lambda: blocklist_excluded or frozenset(),
        load_trusted_networks=lambda: trusted_networks or [],
        load_local_records=lambda: local_records or [],
    )
    buffer = buffer or QueryBuffer(flush=lambda rows: None, flush_seconds=5)
    stats_buffer = stats or ClientStatsBuffer(flush=lambda rows: None, flush_seconds=3600)
    requests = ClientRequestBuffer(flush=lambda rows: None, flush_seconds=3600)
    rtt_buffer = rtt or UpstreamRttBuffer(flush=lambda rows: None, flush_seconds=3600)
    events_buffer = events or QueryEventBuffer(flush=lambda rows: None, flush_seconds=3600)
    foreign_buffer = foreign or ForeignClientBuffer(flush=lambda rows: None, flush_seconds=3600)
    uncached_buffer = uncached or UncacheableBuffer(flush=lambda rows: None, flush_seconds=3600)
    outcomes_buffer = outcomes or CacheOutcomeBuffer(flush=lambda rows: None, flush_seconds=3600)
    cache: TTLCache[bytes] = TTLCache(100)
    return DnsResolver(
        state,
        cache,
        buffer,
        stats_buffer,
        requests,
        rtt_buffer,
        events_buffer,
        foreign_buffer,
        uncached_buffer,
        outcomes_buffer,
        notifications or NotificationBuffer(flush=lambda rows: None),
    )


def test_is_trusted_honors_configured_subnets() -> None:
    resolver = _make_resolver([PolicyRule("*", "*", "forward")], trusted_networks=["10.2.10.0/24"])
    assert resolver.is_trusted("10.2.10.5") is True
    assert resolver.is_trusted("192.168.1.1") is False


def test_is_trusted_without_subnets_trusts_everyone() -> None:
    resolver = _make_resolver([PolicyRule("*", "*", "forward")])
    assert resolver.is_trusted("203.0.113.9") is True


def test_record_foreign_increments_foreign_stat() -> None:
    captured: list[ClientStatAgg] = []
    stats = ClientStatsBuffer(flush=captured.extend, flush_seconds=3600)
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")], trusted_networks=["10.2.10.0/24"], stats=stats
    )
    resolver.record_foreign("192.168.1.50")
    stats.flush()
    assert len(captured) == 1
    assert captured[0].client == "foreign"
    assert captured[0].foreign == 1
    assert captured[0].total == 1


def test_record_foreign_records_source_ip() -> None:
    captured: list[ForeignClientAgg] = []
    foreign = ForeignClientBuffer(flush=captured.extend, flush_seconds=3600)
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")], trusted_networks=["10.2.10.0/24"], foreign=foreign
    )
    resolver.record_foreign("192.168.1.50")
    resolver.record_foreign("192.168.1.50")
    foreign.flush()
    assert len(captured) == 1
    assert captured[0].ip == "192.168.1.50"
    assert captured[0].hits == 2


def test_forward_records_upstream_rtt(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[UpstreamRttAgg] = []
    rtt = UpstreamRttBuffer(flush=captured.extend, flush_seconds=3600)
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(cache_enabled=False),
        upstreams=[UpstreamServer("1.1.1.1", 53, "udp", 100)],
        rtt=rtt,
    )
    reply_bytes = DNSRecord.question("example.com", "A").reply().pack()
    monkeypatch.setattr(DNSRecord, "send", lambda self, *a, **k: reply_bytes)
    resolver.handle(DNSRecord.question("example.com", "A"), "10.0.0.1")
    rtt.flush()
    assert len(captured) == 1
    assert captured[0].address == "1.1.1.1"
    assert captured[0].samples == 1


def _forwarding_resolver(uncached: UncacheableBuffer) -> DnsResolver:
    return _make_resolver(
        [PolicyRule("*", "*", "forward")],
        upstreams=[UpstreamServer("1.1.1.1", 53, "udp", 100)],
        uncached=uncached,
    )


def test_uncacheable_records_nxdomain(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[UncacheableAgg] = []
    uncached = UncacheableBuffer(flush=captured.extend, flush_seconds=3600)
    reply = DNSRecord.question("nope.example", "A").reply()
    reply.header.rcode = RCODE.NXDOMAIN
    reply_bytes = reply.pack()
    monkeypatch.setattr(DNSRecord, "send", lambda self, *a, **k: reply_bytes)
    _forwarding_resolver(uncached).handle(DNSRecord.question("nope.example", "A"), "10.0.0.1")
    uncached.flush()
    assert len(captured) == 1
    assert captured[0].client == "10.0.0.1"
    assert captured[0].domain == "nope.example"
    assert captured[0].reason == "nxdomain"
    assert captured[0].last_ttl is None
    assert captured[0].hits == 1


def test_uncacheable_records_nodata(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[UncacheableAgg] = []
    uncached = UncacheableBuffer(flush=captured.extend, flush_seconds=3600)
    reply_bytes = DNSRecord.question("empty.example", "A").reply().pack()  # NOERROR, no answers
    monkeypatch.setattr(DNSRecord, "send", lambda self, *a, **k: reply_bytes)
    _forwarding_resolver(uncached).handle(DNSRecord.question("empty.example", "A"), "10.0.0.1")
    uncached.flush()
    assert len(captured) == 1
    assert captured[0].reason == "nodata"
    assert captured[0].last_ttl is None


def _soa_auth() -> RR:
    """An authority-section SOA with a 300s MINIMUM, as resolvers return for negatives."""
    return RR(
        "example.com",
        QTYPE.SOA,
        ttl=1800,
        rdata=SOA(
            "ns.example.com",
            "hostmaster.example.com",
            (2021010101, 7200, 3600, 1209600, 300),
        ),
    )


@pytest.mark.parametrize("negative", [False, True])
def test_cached_edns_preserves_control_bits_and_noedns_omits_opt(
    monkeypatch: pytest.MonkeyPatch, negative: bool
) -> None:
    now = 1000.0
    monkeypatch.setattr("mirenai.domain.resolver.time.monotonic", lambda: now)
    resolver = _make_resolver(
        [],
        RuntimeSettings(cache_max_ttl=172800),
        upstreams=[UpstreamServer("1.1.1.1", 53, "udp", 100)],
    )
    request = DNSRecord.question("example.com", "A")
    request.add_ar(EDNS0(udp_len=1232, flags="do"))
    upstream = request.reply()
    if negative:
        upstream.header.rcode = RCODE.NXDOMAIN
        soa = _soa_auth()
        soa.ttl = 86400
        soa.rdata.times = (2021010101, 7200, 3600, 1209600, 86400)
        upstream.add_auth(soa)
    else:
        upstream.add_answer(RR(request.q.qname, QTYPE.A, ttl=86400, rdata=A("1.2.3.4")))
    upstream.add_ar(RR("ns.example.com", QTYPE.A, ttl=86400, rdata=A("1.2.3.5")))
    upstream.add_ar(EDNS0(udp_len=1232, flags="do"))
    sends = 0

    def fake_send(self: DNSRecord, *a: object, **k: object) -> bytes:
        nonlocal sends
        sends += 1
        return upstream.pack()

    monkeypatch.setattr(DNSRecord, "send", fake_send)
    fresh = DNSRecord.parse(resolver.handle(request, "10.0.0.1").pack())
    assert fresh.ar[-1].ttl == 0x8000
    now += 10
    cached_request = DNSRecord.parse(request.pack())
    cached_request.header.id = 42
    cached = DNSRecord.parse(resolver.handle(cached_request, "10.0.0.1").pack())
    opt = cached.ar[-1]
    assert opt.rtype == QTYPE.OPT
    assert opt.ttl == 0x8000  # Version 0, DO set, reserved bits clear.
    assert opt.rclass == 1232
    assert cached.header.id == 42
    assert cached.header.rcode == upstream.header.rcode
    assert cached.ar[0].ttl == 86390
    assert (cached.auth if negative else cached.rr)[0].ttl == 86390

    plain_request = DNSRecord.question("example.com", "A")
    plain_request.header.id = 43
    plain = DNSRecord.parse(resolver.handle(plain_request, "10.0.0.2").pack())
    assert plain.header.id == 43
    assert plain.header.rcode == upstream.header.rcode
    assert all(record.rtype != QTYPE.OPT for record in plain.ar)
    assert plain.header.ar == 1
    assert str(plain.ar[0].rdata) == "1.2.3.5"
    assert sends == 1
    again = DNSRecord.parse(resolver.handle(request, "10.0.0.1").pack())
    assert again.ar[-1].ttl == 0x8000
    assert sends == 1


@pytest.mark.parametrize("cache_enabled", [False, True])
def test_noedns_forward_omits_unsolicited_opt(
    monkeypatch: pytest.MonkeyPatch, cache_enabled: bool
) -> None:
    resolver = _make_resolver(
        [],
        RuntimeSettings(cache_enabled=cache_enabled),
        upstreams=[UpstreamServer("1.1.1.1", 53, "udp", 100)],
    )
    request = DNSRecord.question("example.com", "A")
    upstream = request.reply()
    upstream.add_answer(RR(request.q.qname, QTYPE.A, ttl=300, rdata=A("1.2.3.4")))
    upstream.add_ar(EDNS0(udp_len=1232))
    monkeypatch.setattr(DNSRecord, "send", lambda self, *a, **k: upstream.pack())
    for _ in range(2):
        reply = DNSRecord.parse(resolver.handle(request, "10.0.0.1").pack())
        assert reply.header.ar == 0
        assert reply.ar == []
        assert str(reply.rr[0].rdata) == "1.2.3.4"


def test_negative_cache_nodata_with_soa(monkeypatch: pytest.MonkeyPatch) -> None:
    outcomes_captured: list[CacheOutcomeAgg] = []
    outcomes = CacheOutcomeBuffer(flush=outcomes_captured.extend, flush_seconds=3600)
    uncached_captured: list[UncacheableAgg] = []
    uncached = UncacheableBuffer(flush=uncached_captured.extend, flush_seconds=3600)
    reply = DNSRecord.question("apple.example", "HTTPS").reply()  # NOERROR, no answers
    reply.add_auth(_soa_auth())
    reply_bytes = reply.pack()
    sends = 0

    def fake_send(self: DNSRecord, *a: object, **k: object) -> bytes:
        nonlocal sends
        sends += 1
        return reply_bytes

    monkeypatch.setattr(DNSRecord, "send", fake_send)
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        upstreams=[UpstreamServer("1.1.1.1", 53, "udp", 100)],
        outcomes=outcomes,
        uncached=uncached,
    )

    first = resolver.handle(DNSRecord.question("apple.example", "HTTPS"), "10.0.0.1")
    assert first.header.rcode == RCODE.NOERROR
    assert first.rr == []

    # Second identical query is served from the negative cache, no second upstream send.
    resolver.handle(DNSRecord.question("apple.example", "HTTPS"), "10.0.0.1")
    assert sends == 1

    outcomes.flush()
    uncached.flush()
    assert [row.reason for row in outcomes_captured] == ["cached"]
    assert uncached_captured == []


def test_negative_cache_nxdomain_with_soa(monkeypatch: pytest.MonkeyPatch) -> None:
    outcomes_captured: list[CacheOutcomeAgg] = []
    outcomes = CacheOutcomeBuffer(flush=outcomes_captured.extend, flush_seconds=3600)
    reply = DNSRecord.question("gone.example", "A").reply()
    reply.header.rcode = RCODE.NXDOMAIN
    reply.add_auth(_soa_auth())
    reply_bytes = reply.pack()
    sends = 0

    def fake_send(self: DNSRecord, *a: object, **k: object) -> bytes:
        nonlocal sends
        sends += 1
        return reply_bytes

    monkeypatch.setattr(DNSRecord, "send", fake_send)
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        upstreams=[UpstreamServer("1.1.1.1", 53, "udp", 100)],
        outcomes=outcomes,
    )

    first = resolver.handle(DNSRecord.question("gone.example", "A"), "10.0.0.1")
    assert first.header.rcode == RCODE.NXDOMAIN

    served = resolver.handle(DNSRecord.question("gone.example", "A"), "10.0.0.1")
    assert served.header.rcode == RCODE.NXDOMAIN
    assert sends == 1

    outcomes.flush()
    assert [row.reason for row in outcomes_captured] == ["cached"]


def test_uncacheable_records_zero_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[UncacheableAgg] = []
    uncached = UncacheableBuffer(flush=captured.extend, flush_seconds=3600)
    reply = DNSRecord.question("fast.example", "A").reply()
    reply.add_answer(RR("fast.example", QTYPE.A, ttl=0, rdata=A("1.2.3.4")))
    reply_bytes = reply.pack()
    monkeypatch.setattr(DNSRecord, "send", lambda self, *a, **k: reply_bytes)
    # cache_min_ttl defaults to 0, so a TTL-0 answer clamps to 0 and isn't cached.
    _forwarding_resolver(uncached).handle(DNSRecord.question("fast.example", "A"), "10.0.0.1")
    uncached.flush()
    assert len(captured) == 1
    assert captured[0].reason == "zero-ttl"
    assert captured[0].last_ttl == 0


def test_uncacheable_records_upstream_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[UncacheableAgg] = []
    uncached = UncacheableBuffer(flush=captured.extend, flush_seconds=3600)

    def _boom(self: DNSRecord, *a: object, **k: object) -> bytes:
        raise OSError("unreachable")

    monkeypatch.setattr(DNSRecord, "send", _boom)
    _forwarding_resolver(uncached).handle(DNSRecord.question("down.example", "A"), "10.0.0.1")
    uncached.flush()
    assert len(captured) == 1
    assert captured[0].reason == "upstream-failure"


def test_cacheable_answer_is_not_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[UncacheableAgg] = []
    uncached = UncacheableBuffer(flush=captured.extend, flush_seconds=3600)
    reply = DNSRecord.question("ok.example", "A").reply()
    reply.add_answer(RR("ok.example", QTYPE.A, ttl=300, rdata=A("1.2.3.4")))
    reply_bytes = reply.pack()
    monkeypatch.setattr(DNSRecord, "send", lambda self, *a, **k: reply_bytes)
    _forwarding_resolver(uncached).handle(DNSRecord.question("ok.example", "A"), "10.0.0.1")
    uncached.flush()
    assert captured == []


def test_https_record_is_forwarded_and_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[CacheOutcomeAgg] = []
    outcomes = CacheOutcomeBuffer(flush=captured.extend, flush_seconds=3600)
    reply = DNSRecord.question("cloudflare.com", "HTTPS").reply()
    for rr in RR.fromZone("cloudflare.com. 300 IN HTTPS 1 . alpn=h3,h2 ipv4hint=104.16.132.229"):
        reply.add_answer(rr)
    reply_bytes = reply.pack()
    sends = 0

    def fake_send(self: DNSRecord, *a: object, **k: object) -> bytes:
        nonlocal sends
        sends += 1
        return reply_bytes

    monkeypatch.setattr(DNSRecord, "send", fake_send)
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        upstreams=[UpstreamServer("1.1.1.1", 53, "udp", 100)],
        outcomes=outcomes,
    )

    first = resolver.handle(DNSRecord.question("cloudflare.com", "HTTPS"), "10.0.0.1")
    assert first.q.qtype == QTYPE.HTTPS
    assert [rr.rtype for rr in first.rr] == [QTYPE.HTTPS]

    # Second identical query is served from cache without another upstream send.
    second = resolver.handle(DNSRecord.question("cloudflare.com", "HTTPS"), "10.0.0.1")
    assert [rr.rtype for rr in second.rr] == [QTYPE.HTTPS]
    assert sends == 1

    outcomes.flush()
    assert [row.reason for row in captured] == ["cached"]


def test_outcome_records_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[CacheOutcomeAgg] = []
    outcomes = CacheOutcomeBuffer(flush=captured.extend, flush_seconds=3600)
    reply = DNSRecord.question("ok.example", "A").reply()
    reply.add_answer(RR("ok.example", QTYPE.A, ttl=300, rdata=A("1.2.3.4")))
    reply_bytes = reply.pack()
    monkeypatch.setattr(DNSRecord, "send", lambda self, *a, **k: reply_bytes)
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        upstreams=[UpstreamServer("1.1.1.1", 53, "udp", 100)],
        outcomes=outcomes,
    )
    resolver.handle(DNSRecord.question("ok.example", "A"), "10.0.0.1")
    outcomes.flush()
    assert [row.reason for row in captured] == ["cached"]
    assert captured[0].hits == 1


def test_outcome_records_nxdomain(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[CacheOutcomeAgg] = []
    outcomes = CacheOutcomeBuffer(flush=captured.extend, flush_seconds=3600)
    reply = DNSRecord.question("nope.example", "A").reply()
    reply.header.rcode = RCODE.NXDOMAIN
    reply_bytes = reply.pack()
    monkeypatch.setattr(DNSRecord, "send", lambda self, *a, **k: reply_bytes)
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        upstreams=[UpstreamServer("1.1.1.1", 53, "udp", 100)],
        outcomes=outcomes,
    )
    resolver.handle(DNSRecord.question("nope.example", "A"), "10.0.0.1")
    outcomes.flush()
    assert [row.reason for row in captured] == ["nxdomain"]


def test_handle_records_query_event() -> None:
    captured: list[QueryEvent] = []
    events = QueryEventBuffer(flush=captured.extend, flush_seconds=3600)
    resolver = _make_resolver(
        [PolicyRule("*", "ads.example", "override", "0.0.0.0", 60)], events=events
    )
    resolver.handle(DNSRecord.question("ads.example", "A"), "10.0.0.1")
    events.flush()
    assert len(captured) == 1
    assert captured[0].client == "10.0.0.1"
    assert captured[0].domain == "ads.example"
    assert captured[0].qtype == "A"
    assert captured[0].rcode == "NOERROR"
    assert captured[0].response == "0.0.0.0"


def test_handle_records_query_response_in_log() -> None:
    captured: list[QueryAgg] = []
    buffer = QueryBuffer(flush=captured.extend, flush_seconds=5)
    resolver = _make_resolver(
        [PolicyRule("*", "ads.example", "override", "0.0.0.0", 60)], buffer=buffer
    )
    resolver.handle(DNSRecord.question("ads.example", "A"), "10.0.0.1")
    buffer.flush()
    assert len(captured) == 1
    assert captured[0].domain == "ads.example"
    assert captured[0].last_action == "override"
    assert captured[0].last_response == "0.0.0.0"


def test_deny_returns_nxdomain() -> None:
    resolver = _make_resolver([PolicyRule("*", "*", "deny")])
    reply = resolver.handle(DNSRecord.question("blocked.example", "A"), "1.2.3.4")
    assert reply.header.rcode == RCODE.NXDOMAIN


def test_default_action_denies_unmatched() -> None:
    resolver = _make_resolver([], RuntimeSettings(default_action="deny"))
    reply = resolver.handle(DNSRecord.question("unknown.example", "A"), "9.9.9.9")
    assert reply.header.rcode == RCODE.NXDOMAIN


def test_override_returns_configured_a_record() -> None:
    resolver = _make_resolver([PolicyRule("*", "ads.example", "override", "0.0.0.0", 60)])
    reply = resolver.handle(DNSRecord.question("ads.example", "A"), "1.2.3.4")
    assert reply.header.rcode == RCODE.NOERROR
    assert len(reply.rr) == 1
    assert str(reply.rr[0].rdata) == "0.0.0.0"
    assert reply.rr[0].ttl == 60


def test_forward_without_upstreams_is_servfail() -> None:
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(cache_enabled=False),
    )
    reply = resolver.handle(DNSRecord.question("example.com", "A"), "1.2.3.4")
    assert reply.header.rcode == RCODE.SERVFAIL


def test_blocklist_action_denies_listed_domain() -> None:
    resolver = _make_resolver(
        [PolicyRule("*", "*", "blocklist")],
        RuntimeSettings(cache_enabled=False),
        blocklist=frozenset({"ads.example"}),
    )
    reply = resolver.handle(DNSRecord.question("ads.example", "A"), "1.2.3.4")
    assert reply.header.rcode == RCODE.NXDOMAIN


def test_blocklist_action_denies_subdomain_of_listed_domain() -> None:
    resolver = _make_resolver(
        [PolicyRule("*", "*", "blocklist")],
        RuntimeSettings(cache_enabled=False),
        blocklist=frozenset({"example.com"}),
    )
    reply = resolver.handle(DNSRecord.question("tracker.example.com", "A"), "1.2.3.4")
    assert reply.header.rcode == RCODE.NXDOMAIN


def test_blocklist_action_forwards_unlisted_domain() -> None:
    # Not on the list -> falls through to forward, which SERVFAILs without upstreams.
    resolver = _make_resolver(
        [PolicyRule("*", "*", "blocklist")],
        RuntimeSettings(cache_enabled=False),
        blocklist=frozenset({"ads.example"}),
    )
    reply = resolver.handle(DNSRecord.question("good.example", "A"), "1.2.3.4")
    assert reply.header.rcode == RCODE.SERVFAIL


def test_blocklist_applies_to_plain_forward_client() -> None:
    # Blocklist is global: a plain forwarding client is blocked with no blocklist action.
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(cache_enabled=False),
        blocklist=frozenset({"ads.example"}),
    )
    reply = resolver.handle(DNSRecord.question("ads.example", "A"), "1.2.3.4")
    assert reply.header.rcode == RCODE.NXDOMAIN


def test_excluded_client_bypasses_blocklist() -> None:
    # excluded_from_blocklist -> the blocked name is not denied; it forwards (SERVFAIL w/o upstreams).
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(cache_enabled=False),
        blocklist=frozenset({"ads.example"}),
        blocklist_excluded=frozenset({"1.2.3.4"}),
    )
    reply = resolver.handle(DNSRecord.question("ads.example", "A"), "1.2.3.4")
    assert reply.header.rcode == RCODE.SERVFAIL


def test_aaaa_returns_nodata_when_ipv6_disabled() -> None:
    # ipv6 disabled -> every AAAA query is answered NOERROR with no records (NODATA).
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(ipv6_enabled=False),
    )
    reply = resolver.handle(DNSRecord.question("example.com", "AAAA"), "1.2.3.4")
    assert reply.header.rcode == RCODE.NOERROR
    assert len(reply.rr) == 0
    assert len(reply.auth) == 1
    assert reply.auth[0].rtype == QTYPE.SOA
    assert reply.auth[0].ttl == reply.auth[0].rdata.times[4] == 3600


@pytest.mark.parametrize("ttl", [0, 60, 2147483647])
@pytest.mark.parametrize("source", ["ipv6_disabled", "private_ptr", "override"])
def test_generated_nodata_advertises_configured_negative_ttl(ttl: int, source: str) -> None:
    settings = RuntimeSettings(negative_cache_ttl=ttl, ipv6_enabled=source != "ipv6_disabled")
    policies = [PolicyRule("*", "*", "override", override_response="192.0.2.1")]
    name = "1.0.0.10.in-addr.arpa" if source == "private_ptr" else "example.com"
    qtype = "PTR" if source == "private_ptr" else "AAAA"
    resolver = _make_resolver(policies, settings)
    reply = DNSRecord.parse(resolver.handle(DNSRecord.question(name, qtype), "10.0.0.1").pack())
    assert reply.header.rcode == RCODE.NOERROR
    assert reply.rr == []
    assert len(reply.auth) == 1
    soa = reply.auth[0]
    assert soa.rtype == QTYPE.SOA
    assert str(soa.rname) == name + "."
    assert soa.ttl == soa.rdata.times[4] == ttl


def test_a_query_unaffected_when_ipv6_disabled() -> None:
    # Only AAAA is short-circuited; A still forwards (SERVFAIL without upstreams).
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(ipv6_enabled=False, cache_enabled=False),
    )
    reply = resolver.handle(DNSRecord.question("example.com", "A"), "1.2.3.4")
    assert reply.header.rcode == RCODE.SERVFAIL


def test_aaaa_forwarded_when_ipv6_enabled() -> None:
    # Default (ipv6 enabled) -> AAAA is not short-circuited; it forwards (SERVFAIL w/o upstreams).
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(cache_enabled=False),
    )
    reply = resolver.handle(DNSRecord.question("example.com", "AAAA"), "1.2.3.4")
    assert reply.header.rcode == RCODE.SERVFAIL


def test_private_ptr_drop_is_silent_and_unrecorded() -> None:
    # RFC1918 reverse lookup with no local record -> NODATA, and nothing written to the
    # query/event buffers so the log and stats stay quiet.
    captured: list[QueryAgg] = []
    buffer = QueryBuffer(flush=captured.extend, flush_seconds=5)
    events: list[QueryEvent] = []
    events_buffer = QueryEventBuffer(flush=events.extend, flush_seconds=3600)
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")], buffer=buffer, events=events_buffer
    )
    ptr_name = ip_address("10.4.10.4").reverse_pointer
    reply = resolver.handle(DNSRecord.question(ptr_name, "PTR"), "10.0.0.1")
    buffer.flush()
    events_buffer.flush()
    assert reply.header.rcode == RCODE.NOERROR
    assert len(reply.rr) == 0
    assert captured == []
    assert events == []


def test_private_ptr_forwarded_when_drop_disabled() -> None:
    # drop_private_ptr off -> the private reverse lookup forwards (SERVFAIL w/o upstreams).
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(drop_private_ptr=False, cache_enabled=False),
    )
    ptr_name = ip_address("10.4.10.4").reverse_pointer
    reply = resolver.handle(DNSRecord.question(ptr_name, "PTR"), "10.0.0.1")
    assert reply.header.rcode == RCODE.SERVFAIL


def test_public_ptr_not_dropped() -> None:
    # Only RFC1918 reverse names are dropped; a public-IP PTR still forwards.
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(cache_enabled=False),
    )
    ptr_name = ip_address("8.8.8.8").reverse_pointer
    reply = resolver.handle(DNSRecord.question(ptr_name, "PTR"), "10.0.0.1")
    assert reply.header.rcode == RCODE.SERVFAIL


def test_truncated_udp_response_retries_over_tcp() -> None:
    # UDP answer with TC=1 -> re-send the same upstream over TCP and use that full reply.
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(cache_enabled=False),
        upstreams=[UpstreamServer("9.9.9.9", 53, "udp", 0)],
    )
    request = DNSRecord.question("example.com", "A")
    truncated = request.reply()
    truncated.header.tc = 1
    full = request.reply()
    full.add_answer(RR(request.q.qname, QTYPE.A, ttl=60, rdata=A("1.2.3.4")))

    sent_tcp: list[bool] = []

    def fake_send(address: str, port: int, tcp: bool = False, timeout: float | None = None) -> bytes:
        sent_tcp.append(tcp)
        return (full if tcp else truncated).pack()

    request.send = fake_send  # type: ignore[method-assign]
    reply = resolver.handle(request, "1.2.3.4")

    assert sent_tcp == [False, True]
    assert reply.header.rcode == RCODE.NOERROR
    assert [str(rr.rdata) for rr in reply.rr] == ["1.2.3.4"]


def test_untruncated_udp_response_is_not_retried() -> None:
    # A complete UDP answer (TC=0) is used as-is; no TCP re-send.
    resolver = _make_resolver(
        [PolicyRule("*", "*", "forward")],
        RuntimeSettings(cache_enabled=False),
        upstreams=[UpstreamServer("9.9.9.9", 53, "udp", 0)],
    )
    request = DNSRecord.question("example.com", "A")
    answer = request.reply()
    answer.add_answer(RR(request.q.qname, QTYPE.A, ttl=60, rdata=A("1.2.3.4")))

    sent_tcp: list[bool] = []

    def fake_send(address: str, port: int, tcp: bool = False, timeout: float | None = None) -> bytes:
        sent_tcp.append(tcp)
        return answer.pack()

    request.send = fake_send  # type: ignore[method-assign]
    reply = resolver.handle(request, "1.2.3.4")

    assert sent_tcp == [False]
    assert [str(rr.rdata) for rr in reply.rr] == ["1.2.3.4"]


def test_forward_dispatches_tls_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    from mirenai.domain import resolver as resolver_module

    server = UpstreamServer("1.1.1.1", 853, "udp", 100, True, "cloudflare-dns.com")
    resolver = _make_resolver([], upstreams=[server])
    sent: list[UpstreamServer] = []

    def query(request: DNSRecord, upstream: UpstreamServer, timeout: float) -> DNSRecord:
        sent.append(upstream)
        reply = request.reply()
        reply.add_answer(RR(request.q.qname, QTYPE.A, ttl=60, rdata=A("1.2.3.4")))
        return reply

    monkeypatch.setattr(resolver_module, "query_upstream", query)
    reply = resolver.handle(DNSRecord.question("example.com"), "10.0.0.1")
    assert sent == [server]
    assert [str(rr.rdata) for rr in reply.rr] == ["1.2.3.4"]


def test_failed_tls_upstream_returns_servfail(monkeypatch: pytest.MonkeyPatch) -> None:
    import ssl

    from mirenai.domain import resolver as resolver_module

    server = UpstreamServer("1.1.1.1", 853, "udp", 100, True, "cloudflare-dns.com")
    resolver = _make_resolver([], upstreams=[server])

    def query(request: DNSRecord, upstream: UpstreamServer, timeout: float) -> DNSRecord:
        raise ssl.SSLCertVerificationError("certificate mismatch")

    monkeypatch.setattr(resolver_module, "query_upstream", query)
    reply = resolver.handle(DNSRecord.question("example.com"), "10.0.0.1")
    assert reply.header.rcode == RCODE.SERVFAIL


def test_query_buffer_aggregates_counts() -> None:
    captured: list[QueryAgg] = []
    buffer = QueryBuffer(flush=captured.extend, flush_seconds=5)
    buffer.add("1.2.3.4", "example.com", "A", "deny", "")
    buffer.add("1.2.3.4", "example.com", "A", "deny", "")
    buffer.add("1.2.3.4", "other.com", "AAAA", "forward", "2606:4700:4700::1111")
    buffer.flush()
    by_key = {(row.client, row.domain, row.qtype): row for row in captured}
    assert by_key[("1.2.3.4", "example.com", "A")].count == 2
    assert by_key[("1.2.3.4", "other.com", "AAAA")].count == 1
    assert by_key[("1.2.3.4", "other.com", "AAAA")].last_response == "2606:4700:4700::1111"
