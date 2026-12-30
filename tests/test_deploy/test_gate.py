"""The only way into and out of a user's container (deploy/gate/gate.py)."""

from __future__ import annotations

import asyncio
import importlib.util
import socket
import ssl
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
_spec = importlib.util.spec_from_file_location("seawall_gate", DEPLOY / "gate" / "gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

ALLOWED = frozenset({"allowed.test", ".wide.test"})


def greeting(name: str | None) -> bytes:
    """What a real TLS client sends first."""
    context = ssl.create_default_context()
    context.check_hostname = name is not None
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = context.wrap_bio(incoming, outgoing, server_hostname=name)
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    return outgoing.read()


# --- the list -----------------------------------------------------------------------------------


@pytest.mark.parametrize("host,expected", [
    ("allowed.test", True), ("sub.allowed.test", False), ("notallowed.test", False), ("allowed.test.evil.example", False),
    ("a.wide.test", True), ("a.b.wide.test", True), ("wide.test", False), ("evilwide.test", False), ("", False),
])
def test_only_listed_hosts_match(host, expected):
    assert gate.is_listed(host, ALLOWED) is expected


def test_the_list_that_ships_names_whole_hosts_and_no_broad_domains():
    hosts = gate.read_allowlist(DEPLOY / "gate" / "allowlist.txt")
    assert {"api.deepseek.com", "dashscope.aliyuncs.com", "open.bigmodel.cn", "pypi.org", "registry.npmjs.org"} <= hosts
    # Anyone can get a name under these (a storage bucket, a site), so they must not be opened wide.
    assert [host for host in hosts if host.startswith(".")] == [".cn-beijing.maas.aliyuncs.com"]


def test_a_user_can_add_whole_hosts_but_no_domains():
    assert gate.read_extra_hosts(" GitHub.com, docs.python.org ,") == {"github.com", "docs.python.org"}
    assert gate.read_extra_hosts("") == frozenset()
    for bad in (".github.com", "*.github.com", "localhost", "github.com,.com"):
        with pytest.raises(ValueError):
            gate.read_extra_hosts(bad)


# --- what is asked for --------------------------------------------------------------------------


def test_only_tunnels_to_port_443_are_asked_for():
    assert gate.parse_request(b"CONNECT Allowed.Test.:443 HTTP/1.1\r\n\r\n") == "allowed.test"
    for head in (b"GET http://allowed.test/ HTTP/1.1", b"CONNECT allowed.test:22 HTTP/1.1", b"CONNECT allowed.test HTTP/1.1",
                 b"CONNECT :443x HTTP/1.1", b"", b"\xff\xfe\x00"):
        with pytest.raises(gate.Refused):
            gate.parse_request(head)


@pytest.mark.parametrize("address,public", [
    ("8.8.8.8", True), ("127.0.0.1", False), ("10.1.2.3", False), ("172.17.0.1", False), ("192.168.1.1", False),
    ("169.254.169.254", False), ("100.100.100.200", False), ("0.0.0.0", False), ("224.0.0.1", False), ("255.255.255.255", False),
])
async def test_a_host_that_leads_to_an_internal_address_is_refused(monkeypatch, address, public):
    """100.100.100.200 is where Alibaba Cloud's machines get their credentials, 169.254.169.254 most others'."""
    entry = lambda a: (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 443))  # noqa: E731
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [entry("8.8.4.4"), entry(address)])
    if public:
        assert await gate.resolve("allowed.test") == ["8.8.4.4", address]
    else:
        with pytest.raises(gate.Refused, match="internal address"):
            await gate.resolve("allowed.test")


# --- the greeting -------------------------------------------------------------------------------


def test_the_name_in_a_real_greeting_is_found():
    assert gate.names_in_greeting(greeting("allowed.test")) == ["allowed.test"]
    assert gate.names_in_greeting(greeting(None)) == []


def test_a_damaged_greeting_is_an_error_never_a_crash_or_a_pass():
    whole = greeting("allowed.test")
    for cut in range(len(whole)):
        with pytest.raises(ValueError):
            gate.names_in_greeting(whole[:cut])
    for at in range(len(whole)):
        damaged = whole[:at] + bytes([whole[at] ^ 0xFF]) + whole[at + 1:]
        try:
            gate.names_in_greeting(damaged)
        except ValueError:
            pass


# --- the whole way ------------------------------------------------------------------------------


class Site:
    """The far side: records what arrives and sends it back in capitals."""

    def __init__(self) -> None:
        self.received = b""

    async def serve(self, reader, writer) -> None:
        while data := await reader.read(65536):
            self.received += data
            writer.write(data.upper())
            await writer.drain()
        writer.close()


@pytest.fixture
async def proxy(monkeypatch):
    """``await proxy()`` opens a connection to a running proxy whose allowed hosts all lead to ``proxy.site``."""
    site = Site()
    far = await asyncio.start_server(site.serve, "127.0.0.1", 0)
    monkeypatch.setattr(gate, "connect", lambda host: asyncio.open_connection(*far.sockets[0].getsockname()))
    monkeypatch.setattr(gate, "REQUEST_TIMEOUT", 0.5)
    near = await asyncio.start_server(gate.WayOut(ALLOWED).handle, "127.0.0.1", 0, limit=16384)

    async def open_():
        return await asyncio.open_connection(*near.sockets[0].getsockname())

    open_.site = site
    yield open_
    near.close()
    far.close()


async def ask(proxy, request: bytes):
    reader, writer = await proxy()
    writer.write(request)
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    return head, reader, writer


async def test_an_allowed_connection_is_passed_along_unchanged_both_ways(proxy, capsys):
    head, reader, writer = await ask(proxy, b"CONNECT allowed.test:443 HTTP/1.1\r\nHost: x\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200 ")
    hello, big = greeting("allowed.test"), b"payload " * 100_000
    writer.write(hello)
    assert await asyncio.wait_for(reader.readexactly(len(hello)), 5) == hello.upper()
    writer.write(big)
    assert await asyncio.wait_for(reader.readexactly(len(big)), 5) == big.upper()
    writer.write_eof()
    assert await asyncio.wait_for(reader.read(), 5) == b""  # the end is passed along too
    assert proxy.site.received == hello + big
    assert "allowed allowed.test" in capsys.readouterr().out


@pytest.mark.parametrize("request_,reason", [
    (b"CONNECT other.test:443 HTTP/1.1\r\n\r\n", b"other.test is not on the list"),
    (b"GET http://allowed.test/ HTTP/1.1\r\n\r\n", b"only https://"),
    (b"CONNECT allowed.test:22 HTTP/1.1\r\n\r\n", b"only port 443"),
])
async def test_a_refusal_says_why_in_the_status_line(proxy, request_, reason, capsys):
    head, reader, _ = await ask(proxy, request_)
    assert head.startswith(b"HTTP/1.1 403 ") and reason in head.split(b"\r\n")[0]
    assert reason in await asyncio.wait_for(reader.read(), 5)  # and then it hangs up
    assert proxy.site.received == b"" and "REFUSED" in capsys.readouterr().out


async def test_a_refusal_cannot_be_used_to_forge_an_answer_or_a_log_line(proxy, capsys):
    head, _, _ = await ask(proxy, b"CONNECT a\x1b[2J\nX-Forged:1:443 HTTP/1.1\r\n\r\n")
    assert head.count(b"\r\n") == 5 and b"\x1b" not in head and b"\nX-Forged" not in head
    assert "\x1b" not in capsys.readouterr().out


@pytest.mark.parametrize("first", [
    greeting("other.test"), greeting(None), b"GET / HTTP/1.1\r\nHost: other.test\r\n\r\n",
    b"\x16\x03\x01\x00\x05\x01\x00\x10\x00\x00",  # a greeting that goes on in a second record
], ids=["another host", "no host", "not TLS", "split up"])
async def test_a_tunnel_used_for_something_else_is_cut_before_a_byte_gets_out(proxy, first):
    head, reader, writer = await ask(proxy, b"CONNECT allowed.test:443 HTTP/1.1\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200 ")
    writer.write(first)
    assert await asyncio.wait_for(reader.read(), 5) == b""
    assert proxy.site.received == b""


async def test_a_client_that_says_nothing_is_dropped(proxy):
    reader, _ = await proxy()
    assert await asyncio.wait_for(reader.read(), 5) == b""
    _, reader, _ = await ask(proxy, b"CONNECT allowed.test:443 HTTP/1.1\r\n\r\n")
    assert await asyncio.wait_for(reader.read(), 5) == b""


async def test_a_host_that_does_not_answer_is_a_clear_error(monkeypatch):
    async def unreachable(*args, **kwargs):
        tried.append(args[0])
        raise OSError("no route")

    async def addresses(host):
        return ["192.0.2.1", "192.0.2.2"]

    tried: list[str] = []
    monkeypatch.setattr(gate, "resolve", addresses)
    monkeypatch.setattr(asyncio, "open_connection", unreachable)
    with pytest.raises(gate.Refused, match="does not answer") as refused:
        await gate.connect("allowed.test")
    assert refused.value.status == 502 and tried == ["192.0.2.1", "192.0.2.2"] * 2


# --- the way in ---------------------------------------------------------------------------------


async def test_the_way_in_passes_everything_on_and_closes_when_seawall_is_not_there():
    site = Site()
    inner = await asyncio.start_server(site.serve, "127.0.0.1", 0)
    outer = await asyncio.start_server(gate.WayIn(*inner.sockets[0].getsockname()).handle, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(*outer.sockets[0].getsockname())
    writer.write(b"get / http/1.1")
    assert await asyncio.wait_for(reader.readexactly(14), 5) == b"GET / HTTP/1.1"
    writer.close()
    inner.close()

    reader, writer = await asyncio.open_connection(*outer.sockets[0].getsockname())
    assert await asyncio.wait_for(reader.read(), 5) == b""
    writer.close()
    outer.close()
