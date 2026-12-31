"""The only way into and out of a user's container.

**The way in** (port 8765) passes connections on to Seawall, unread; Seawall checks the token itself.

**The way to the model** (port 8766) adds the user's API key to Seawall's requests and sends them to the
provider, by the interface that ``GATE_MODEL_API`` names. The key is only here: a command that the agent was talked into running cannot find it in the
container, and so cannot give it away. All it can do is ask the model something.

**The way out** (port 3128) is an HTTP proxy. How far it leads is set by ``GATE_NETWORK``:

- ``open``: to every public host, on ports 443 and 80 only (so no mail, no SSH);
- ``list``: over HTTPS to the hosts in ``allowlist.txt`` and ``GATE_EXTRA_HOSTS`` (names with commas
  between). The greeting that opens the encrypted connection must then name the same host: many sites
  share the machines of a large CDN, so a tunnel to a listed host could otherwise reach another one.

Either way it never leads to an internal address, such as the server's own network or the address where
cloud machines hand out their credentials. Nothing that is encrypted is decrypted.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

WAY_IN, TO_MODEL, WAY_OUT = 8765, 8766, 3128
MAX_CONNECTIONS = 128
REQUEST_TIMEOUT = 10.0  # to say where to, and to send the greeting
CONNECT_TIMEOUT = 2.5  # for each address of a host, which are all tried twice
IDLE_TIMEOUT = 15 * 60.0  # a model may think for a while before it answers

# The interfaces to models, by the name of Seawall's profile for them, and the one path that each lets through.
MODEL_APIS = {"openai-compatible": "/chat/completions", "openai-responses": "/responses", "claude-api": "/messages"}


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


def parse_request(head: bytes) -> tuple[str, int, bytes]:
    """Where a proxy request wants to go: host, port, and for plain HTTP the request to send there."""
    first, _, rest = head.decode("latin-1").partition("\r\n")
    method, _, target = first.partition(" ")
    target, _, version = target.partition(" ")
    if method == "CONNECT":
        host, _, port = target.rpartition(":")
        if port != "443":
            raise Refused("only ports 443 and 80 can be reached from here")
        return clean(host), 443, b""
    try:
        url = urlsplit(target)
        port_ = url.port or 80
    except ValueError as exc:
        raise Refused("this is not an address", 400) from exc
    if url.scheme != "http" or not url.hostname:
        raise Refused("this is not an address", 400)
    if port_ != 80:
        raise Refused("only ports 443 and 80 can be reached from here")
    path = (url.path or "/") + (f"?{url.query}" if url.query else "")
    return clean(url.hostname), 80, rewrite(f"{method} {path} {version}", rest, drop=("proxy-", "connection"), add=[])


def clean(host: str) -> str:
    return host.lower().rstrip(".")


def rewrite(first: str, headers: str, *, drop: tuple[str, ...], add: list[str]) -> bytes:
    """A request head without the headers that begin with ``drop``. One request for each connection."""
    kept = [line for line in headers.split("\r\n") if line and not line.lower().startswith(drop)]
    return "\r\n".join([first, *kept, *add, "Connection: close", "", ""]).encode("latin-1")


async def resolve(host: str) -> list[str]:
    """The addresses of ``host``, all of which must be public. IPv4 only."""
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


async def connect(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to one of the checked addresses (not to the name, which could resolve anew)."""
    for address in await resolve(host) * 2:
        try:
            return await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_TIMEOUT)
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
    """The first TLS record, once it is certain that it names ``host`` and nothing else."""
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


async def read_head(reader: asyncio.StreamReader) -> bytes:
    try:
        return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), REQUEST_TIMEOUT)
    except asyncio.LimitOverrunError as exc:
        raise Refused("the request is too long", 400) from exc


class Door:
    """Something that takes connections. A refusal is answered and logged; anything else just ends it."""

    def __init__(self, seawall: tuple[str, int]) -> None:
        self.seawall = seawall
        self.open = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = (writer.get_extra_info("peername") or ("?",))[0]
        self.open += 1
        try:
            await self.serve(client, reader, writer)
        except Refused as refusal:
            log(client, "REFUSED", refusal.reason)
            try:
                writer.write(self.refusal(refusal))
                await writer.drain()
            except OSError:
                pass
        except (OSError, EOFError, asyncio.TimeoutError):
            pass  # one side went away; there is nobody to tell
        finally:
            self.open -= 1
            writer.close()

    async def serve(self, client: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raise NotImplementedError

    def refusal(self, refusal: Refused) -> bytes:
        return refusal_page(refusal)

    async def check(self, client: str) -> None:
        """The ways to the model and out are for this user's Seawall alone, whoever else can reach the port."""
        if self.open > MAX_CONNECTIONS:
            raise Refused("too many connections at once", 503)
        found = await asyncio.get_running_loop().getaddrinfo(*self.seawall, family=socket.AF_INET)
        if client not in {entry[4][0] for entry in found}:
            raise Refused("this gate belongs to somebody else")


class WayIn(Door):
    """Passes every connection on to Seawall. While it is not up, connections close at once."""

    async def serve(self, client: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        answers, inner = await asyncio.wait_for(asyncio.open_connection(*self.seawall), CONNECT_TIMEOUT)
        try:
            await join((reader, writer), (answers, inner))
        finally:
            inner.close()


class ToModel(Door):
    """Sends chat requests to the provider with the user's key, and nothing else."""

    def __init__(self, seawall: tuple[str, int], url: str, key: str, api: str = "openai-compatible") -> None:
        super().__init__(seawall)
        parts = urlsplit(url)
        self.host, self.path, self.action, self.key = parts.hostname or "", parts.path.rstrip("/"), MODEL_APIS[api], key
        self.tls = ssl.create_default_context() if parts.scheme == "https" else None
        self.port = parts.port or (443 if self.tls else 80)

    async def serve(self, client: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await read_head(reader)
        await self.check(client)
        first, _, rest = head.decode("latin-1").partition("\r\n")
        if first.split(" ")[:2] != ["POST", f"/v1{self.action}"]:
            raise Refused(f"only POST /v1{self.action} leads anywhere", 404)
        head = rewrite(
            f"POST {self.path}{self.action} HTTP/1.1", rest,
            drop=("host:", "authorization:", "x-api-key:", "proxy-", "connection:"),
            add=[f"Host: {self.host}" + ("" if self.port in (80, 443) else f":{self.port}"), f"Authorization: Bearer {self.key}"],
        )
        try:
            answers, provider = await asyncio.wait_for(asyncio.open_connection(self.host, self.port, ssl=self.tls), 10)
        except (OSError, asyncio.TimeoutError) as exc:
            raise Refused(f"cannot connect to {self.host}", 502) from exc
        try:
            provider.write(head)
            log(client, "model", self.host)
            await join((reader, writer), (answers, provider))
        finally:
            provider.close()

    def refusal(self, refusal: Refused) -> bytes:
        """In the form in which providers report errors, so that Seawall passes the reason on."""
        body = json.dumps({"error": {"message": refusal.reason, "type": "gate"}}).encode()
        return (
            f"HTTP/1.1 {refusal.status} Refused\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode() + body


class WayOut(Door):
    def __init__(self, seawall: tuple[str, int], allowlist: frozenset[str] | None) -> None:
        """``allowlist`` is None when every public host may be reached."""
        super().__init__(seawall)
        self.allowlist = allowlist

    async def serve(self, client: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await read_head(reader)
        await self.check(client)
        host, port, request = parse_request(head)
        if self.allowlist is not None:
            if port != 443:
                raise Refused("only https:// addresses can be reached from here")
            if not is_listed(host, self.allowlist):
                raise Refused(f"{host} is not on the list of allowed hosts")
        answers, upstream = await connect(host, port)
        try:
            if port == 443:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                if self.allowlist is not None:
                    try:
                        request = await asyncio.wait_for(read_greeting(reader, host), REQUEST_TIMEOUT)
                    except Refused as refusal:  # in a tunnel, an answer would be taken for the other side's
                        return log(client, "REFUSED", refusal.reason)
            upstream.write(request)
            log(client, "allowed", host)
            await join((reader, writer), (answers, upstream))
        finally:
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
    env = os.environ
    host, _, port = env.get("GATE_SEAWALL", "seawall:8765").rpartition(":")
    seawall = (host, int(port))
    network = env.get("GATE_NETWORK", "list")
    if network not in ("open", "list"):
        sys.exit(f"GATE_NETWORK must be open or list, not {network!r}")
    allowlist = None
    if network == "list":
        allowlist = read_allowlist(Path(sys.argv[1])) | read_extra_hosts(env.get("GATE_EXTRA_HOSTS", ""))
    doors: list[tuple[Door, int]] = [(WayIn(seawall), WAY_IN), (WayOut(seawall, allowlist), WAY_OUT)]
    if env.get("GATE_MODEL_URL"):
        api = env.get("GATE_MODEL_API") or "openai-compatible"
        if api not in MODEL_APIS:
            sys.exit(f"GATE_MODEL_API must be one of {', '.join(MODEL_APIS)}, not {api!r}")
        doors.append((ToModel(seawall, env["GATE_MODEL_URL"], env.get("GATE_MODEL_KEY", ""), api), TO_MODEL))
    servers = [await asyncio.start_server(door.handle, "0.0.0.0", at, limit=65536) for door, at in doors]
    print("letting out to:", "every public host" if allowlist is None else ", ".join(sorted(allowlist)), flush=True)
    await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == "__main__":
    asyncio.run(main())
