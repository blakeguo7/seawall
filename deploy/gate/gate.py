"""The only way into and out of a user's container.

The way in (port 8765) passes connections on to Seawall, unread; Seawall checks the token itself.

The way out (port 3128) is an HTTPS proxy that knows a short list of hosts. A connection must pass four checks, or it is refused:

1. it asks for a tunnel (``CONNECT``) to port 443: no plain HTTP, no other port;
2. the host it names is in ``allowlist.txt``, or in ``GATE_EXTRA_HOSTS`` (names with commas between);
3. that host does not resolve to an internal address, such as the server's own network or the
   address where cloud machines hand out their credentials;
4. the greeting that opens the encrypted connection names the same host. Many sites share the
   machines of a large CDN, so a tunnel to an allowed host could otherwise reach a different one.

Nothing is decrypted: the greeting is sent in the clear, and the rest is passed along unread. What
this cannot see is therefore what is sent, only where to.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import sys
import time
from pathlib import Path

WAY_IN, WAY_OUT = 8765, 3128
MAX_CONNECTIONS = 256
REQUEST_TIMEOUT = 10.0  # to say where to, and to send the greeting
CONNECT_TIMEOUT = 2.5  # for each address of a host, which are all tried twice
IDLE_TIMEOUT = 15 * 60.0  # a model may think for a while before it answers


class Refused(Exception):
    """Ends a connection. The reason goes into the answer, so that the agent can understand it."""

    def __init__(self, reason: str, status: int = 403) -> None:
        super().__init__(reason)
        self.reason, self.status = reason, status


def read_allowlist(path: Path) -> frozenset[str]:
    lines = (line.split("#", 1)[0].strip().lower() for line in path.read_text().splitlines())
    return frozenset(line for line in lines if line)


def read_extra_hosts(value: str) -> frozenset[str]:
    """Hosts the user added. Whole names only: a leading dot would open a whole domain."""
    hosts = frozenset(host.strip().lower() for host in value.split(",") if host.strip())
    for host in hosts:
        if host.startswith(".") or "." not in host or "*" in host:
            raise ValueError(f"not a whole host name: {host!r}")
    return hosts


def is_listed(host: str, allowlist: frozenset[str]) -> bool:
    """``host`` itself is listed, or a domain above it is with a leading dot."""
    labels = host.split(".")
    return host in allowlist or any("." + ".".join(labels[i:]) in allowlist for i in range(1, len(labels)))


def parse_request(head: bytes) -> str:
    """Checks 1: the host a ``CONNECT`` request names."""
    method, _, rest = head.decode("latin-1").partition(" ")
    target = rest.split(" ", 1)[0]
    if method != "CONNECT":
        raise Refused("only https:// addresses can be reached from here")
    host, _, port = target.rpartition(":")
    if port != "443":
        raise Refused("only port 443 can be reached from here")
    return host.lower().rstrip(".")


async def resolve(host: str) -> list[str]:
    """Check 3: the addresses of ``host``, all of which must be public. IPv4 only."""
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise Refused(f"{host} has no address", 502) from exc
    addresses = list(dict.fromkeys(entry[4][0] for entry in found))
    if not all(is_public(address) for address in addresses):
        raise Refused(f"{host} leads to an internal address")
    return addresses


def is_public(address: str) -> bool:
    parsed = ipaddress.ip_address(address)
    return parsed.is_global and not parsed.is_multicast


async def connect(host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to one of the checked addresses (not to the name, which could resolve anew)."""
    for address in await resolve(host) * 2:
        try:
            return await asyncio.wait_for(asyncio.open_connection(address, 443), CONNECT_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            continue
    raise Refused(f"{host} does not answer", 502)


def names_in_greeting(record: bytes) -> list[str]:
    """The host names in a TLS ClientHello (RFC 8446, section 4.1.2, and RFC 6066, section 3).

    ``record`` is one whole TLS record. Anything unexpected raises ValueError.
    """

    def take(data: bytes, count: int) -> tuple[bytes, bytes]:
        if len(data) < count:
            raise ValueError("cut short")
        return data[:count], data[count:]

    def block(data: bytes, width: int) -> tuple[bytes, bytes]:
        """A field that begins with its own length, ``width`` bytes long; and what follows it."""
        size, data = take(data, width)
        return take(data, int.from_bytes(size, "big"))

    kind, rest = take(record[5:], 1)
    if record[:1] != b"\x16" or kind != b"\x01":
        raise ValueError("not a ClientHello")
    hello, _ = block(rest, 3)  # raises if the greeting goes on in another record
    _, hello = take(hello, 2 + 32)  # version, random
    _, hello = block(hello, 1)  # session id
    _, hello = block(hello, 2)  # cipher suites
    _, hello = block(hello, 1)  # compression methods
    extensions, _ = block(hello, 2)
    names = []
    while extensions:
        number, extensions = take(extensions, 2)
        content, extensions = block(extensions, 2)
        if number == b"\x00\x00":  # server_name
            entries, _ = block(content, 2)
            while entries:
                _, entries = take(entries, 1)
                name, entries = block(entries, 2)
                names.append(name.decode("ascii").lower())
    return names


async def read_greeting(reader: asyncio.StreamReader, host: str) -> bytes:
    """Check 4: the first TLS record, once it is certain that it names ``host`` and nothing else."""
    header = await reader.readexactly(5)
    record = header + await reader.readexactly(min(int.from_bytes(header[3:5], "big"), 16384 + 256))
    try:
        names = names_in_greeting(record)
    except ValueError as exc:
        raise Refused(f"the connection to {host} does not begin with a TLS greeting: {exc}") from exc
    if names != [host]:
        raise Refused(f"a tunnel to {host} was used for {names or 'an unnamed host'}")
    return record


async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Pass bytes along until the sender is done."""
    while data := await asyncio.wait_for(reader.read(65536), IDLE_TIMEOUT):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def join(
    one: tuple[asyncio.StreamReader, asyncio.StreamWriter], other: tuple[asyncio.StreamReader, asyncio.StreamWriter]
) -> None:
    """Connect two connections with each other until both are done."""
    both = [asyncio.create_task(pump(one[0], other[1])), asyncio.create_task(pump(other[0], one[1]))]
    try:
        await asyncio.gather(*both)
    finally:
        for task in both:
            task.cancel()


class WayIn:
    """Passes every connection on to Seawall."""

    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        inner: asyncio.StreamWriter | None = None
        try:
            answers, inner = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), CONNECT_TIMEOUT)
            await join((reader, writer), (answers, inner))
        except (OSError, EOFError, asyncio.TimeoutError):
            pass  # Seawall is not up yet, or one side went away: the caller sees the connection close
        finally:
            writer.close()
            if inner is not None:
                inner.close()


class WayOut:
    def __init__(self, allowlist: frozenset[str]) -> None:
        self.allowlist = allowlist
        self.open = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = (writer.get_extra_info("peername") or ("?",))[0]
        self.open += 1
        try:
            await self.serve(client, reader, writer)
        except (OSError, EOFError, asyncio.TimeoutError):
            pass  # one side went away; there is nobody to tell
        finally:
            self.open -= 1
            writer.close()

    async def serve(self, client: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        host, tunnel = "?", False
        upstream: asyncio.StreamWriter | None = None
        try:
            if self.open > MAX_CONNECTIONS:
                raise Refused("too many connections at once", 503)
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), REQUEST_TIMEOUT)
            except asyncio.LimitOverrunError as exc:
                raise Refused("the request is too long", 400) from exc
            host = parse_request(head)
            if not is_listed(host, self.allowlist):
                raise Refused(f"{host} is not on the list of allowed hosts")
            answers, upstream = await connect(host)
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            tunnel = True
            upstream.write(await asyncio.wait_for(read_greeting(reader, host), REQUEST_TIMEOUT))
            log(client, "allowed", host)
            await join((reader, writer), (answers, upstream))
        except Refused as refusal:
            log(client, "REFUSED", refusal.reason)
            if not tunnel:  # inside a tunnel an answer would be taken for the other side's
                writer.write(refusal_page(refusal))
                await writer.drain()
        finally:
            if upstream is not None:
                upstream.close()


def refusal_page(refusal: Refused) -> bytes:
    """The reason is in the status line too: for a tunnel, most programs show only that."""
    reason = "".join(ch if " " <= ch <= "~" else "?" for ch in refusal.reason)[:200]
    body = f"{reason}\n".encode()
    return (
        f"HTTP/1.1 {refusal.status} {reason}\r\nContent-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode() + body


def log(client: str, verdict: str, what: str) -> None:
    printable = "".join(ch if ch.isprintable() else "?" for ch in what)[:300]
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), client, verdict, printable, flush=True)


async def main() -> None:
    allowlist = read_allowlist(Path(sys.argv[1])) | read_extra_hosts(os.environ.get("GATE_EXTRA_HOSTS", ""))
    host, _, port = os.environ.get("GATE_SEAWALL", "seawall:8765").rpartition(":")
    way_in = await asyncio.start_server(WayIn(host, int(port)).handle, "0.0.0.0", WAY_IN)
    way_out = await asyncio.start_server(WayOut(allowlist).handle, "0.0.0.0", WAY_OUT, limit=16384)
    print(f"letting out to: {', '.join(sorted(allowlist))}", flush=True)
    async with way_in, way_out:
        await asyncio.gather(way_in.serve_forever(), way_out.serve_forever())


if __name__ == "__main__":
    asyncio.run(main())
