import pytest

from mirenai.domain.network import NetworkFilter
from mirenai.workers.dns_server import ScreeningDNSHandler


def test_empty_filter_trusts_all() -> None:
    f = NetworkFilter.from_cidrs([])
    assert f.is_trusted("1.2.3.4") is True
    assert f.is_trusted("::1") is True


def test_filter_matches_configured_subnet() -> None:
    f = NetworkFilter.from_cidrs(["10.2.10.0/24"])
    assert f.is_trusted("10.2.10.1") is True
    assert f.is_trusted("10.2.10.255") is True
    assert f.is_trusted("10.2.11.1") is False


def test_filter_supports_multiple_subnets() -> None:
    f = NetworkFilter.from_cidrs(["10.2.10.0/24", "192.168.0.0/16"])
    assert f.is_trusted("10.2.10.5") is True
    assert f.is_trusted("192.168.50.50") is True
    assert f.is_trusted("172.16.0.1") is False


def test_filter_ipv6_subnet() -> None:
    f = NetworkFilter.from_cidrs(["2001:db8::/32"])
    assert f.is_trusted("2001:db8::1") is True
    assert f.is_trusted("2001:dead::1") is False


def test_filter_v4_and_v6_do_not_cross_match() -> None:
    f = NetworkFilter.from_cidrs(["0.0.0.0/0"])
    assert f.is_trusted("1.2.3.4") is True
    assert f.is_trusted("::1") is False  # a v6 address must not match a v4 network


def test_filter_invalid_address_is_not_trusted() -> None:
    f = NetworkFilter.from_cidrs(["10.0.0.0/8"])
    assert f.is_trusted("not-an-ip") is False


def test_from_cidrs_skips_invalid_entries() -> None:
    f = NetworkFilter.from_cidrs(["10.0.0.0/8", "garbage", "bad/cidr"])
    assert f.is_trusted("10.1.2.3") is True
    assert len(f.networks) == 1


class _FakeResolver:
    def __init__(self, trusted: bool) -> None:
        self._trusted = trusted
        self.recorded: list[str] = []

    def is_trusted(self, ip: str) -> bool:
        return self._trusted

    def record_foreign(self, ip: str) -> None:
        self.recorded.append(ip)


class _FakeServer:
    def __init__(self, resolver: object) -> None:
        self.resolver = resolver


def _make_handler(resolver: object, client_ip: str) -> ScreeningDNSHandler:
    handler = object.__new__(ScreeningDNSHandler)
    handler.server = _FakeServer(resolver)
    handler.client_address = (client_ip, 12345)
    return handler


def test_handler_drops_untrusted_client() -> None:
    resolver = _FakeResolver(trusted=False)
    handler = _make_handler(resolver, "192.168.1.9")
    # Returns without raising and without touching the socket (super().handle not called).
    handler.handle()
    assert resolver.recorded == ["192.168.1.9"]


def test_handler_passes_trusted_client(monkeypatch: pytest.MonkeyPatch) -> None:
    import dnslib.server as server_mod

    called: list[bool] = []
    monkeypatch.setattr(server_mod.DNSHandler, "handle", lambda self: called.append(True))
    resolver = _FakeResolver(trusted=True)
    handler = _make_handler(resolver, "10.2.10.5")
    import socket
    handler.server.socket_type = socket.SOCK_DGRAM
    handler.handle()
    assert called == [True]
    assert resolver.recorded == []


def test_trusted_tcp_query_accepts_fragmented_length_and_body() -> None:
    import socket
    from types import SimpleNamespace
    from unittest.mock import Mock

    class FragmentedSocket:
        def __init__(self) -> None:
            self.parts = [b"\x00", b"\x04", b"ab", b"cd"]
            self.sent = b""

        def recv(self, size: int) -> bytes:
            part = self.parts.pop(0) if self.parts else b""
            assert len(part) <= size
            return part

        def sendall(self, data: bytes) -> None:
            self.sent += data

    handler = _make_handler(_FakeResolver(trusted=True), "10.2.10.5")
    logger = SimpleNamespace(log_recv=Mock(), log_send=Mock(), log_error=Mock())
    handler.server.socket_type = socket.SOCK_STREAM
    handler.server.logger = logger
    handler.request = FragmentedSocket()
    handler.get_reply = Mock(return_value=b"reply")
    handler.handle()
    handler.get_reply.assert_called_once_with(b"abcd")
    assert handler.request.sent == b"\x00\x05reply"
    logger.log_error.assert_not_called()


@pytest.mark.parametrize("parts", [[b"\x00", b""], [b"\x00\x04", b"ab", b""]])
def test_truncated_tcp_query_is_not_passed_to_resolver(parts: list[bytes]) -> None:
    import socket
    from types import SimpleNamespace
    from unittest.mock import Mock

    handler = _make_handler(_FakeResolver(trusted=True), "10.2.10.5")
    handler.server.socket_type = socket.SOCK_STREAM
    handler.server.logger = SimpleNamespace(log_error=Mock())
    handler.request = SimpleNamespace(recv=Mock(side_effect=parts), sendall=Mock())
    handler.get_reply = Mock()
    handler.handle()
    handler.get_reply.assert_not_called()
    handler.request.sendall.assert_not_called()
    handler.server.logger.log_error.assert_called_once_with(handler, "Request Truncated")


def test_fragmented_tcp_dns_request_resolves() -> None:
    import socket
    import struct
    from types import SimpleNamespace
    from unittest.mock import Mock

    from dnslib import DNSRecord

    class Resolver(_FakeResolver):
        def resolve(self, request: DNSRecord, handler: object) -> DNSRecord:
            return request.reply()

    request = DNSRecord.question("example.com").pack()
    frame = struct.pack("!H", len(request)) + request
    pieces = [frame[:1], frame[1:2], frame[2:5], frame[5:]]
    handler = _make_handler(Resolver(trusted=True), "10.2.10.5")
    handler.server.socket_type = socket.SOCK_STREAM
    handler.server.logger = SimpleNamespace(
        log_recv=Mock(), log_send=Mock(), log_error=Mock(),
        log_request=Mock(), log_reply=Mock(),
    )
    handler.request = SimpleNamespace(recv=Mock(side_effect=pieces), sendall=Mock())
    handler.handle()
    response = handler.request.sendall.call_args.args[0]
    assert struct.unpack("!H", response[:2])[0] == len(response[2:])
    assert str(DNSRecord.parse(response[2:]).q.qname) == "example.com."
    handler.server.logger.log_error.assert_not_called()
