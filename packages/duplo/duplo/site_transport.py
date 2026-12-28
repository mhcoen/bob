"""Direct, single-hop public HTTP. All dialing uses validated numeric addresses."""

from __future__ import annotations

import http.client
import socket
import ssl
import time
import zlib
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from .site_contract import address, clean

AGENT = "Duplo/1.0"
REDIRECT = (301, 302, 303, 307, 308)
MIB = 1 << 20


class Halt(Exception):
    """A job has reached a boundary."""


class Denied(Exception):
    """Skip this page."""


class RobotsDenied(Denied):
    """No content request may be sent to this address."""


class Redirect(Exception):
    """A different origin requires separate consent."""


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes


def origin(url):
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}"


def upgrade(src, dst):
    return origin(src).startswith("http:") and origin(dst) == origin(src).replace(
        "http:", "https:", 1
    )


def connect(host, port, timeout):
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not answers:
        raise Denied("No network address")
    for answer in answers:
        address(answer[4][0])
    deadline = time.monotonic() + timeout
    for family, kind, proto, _, endpoint in answers:
        s = socket.socket(family, kind, proto)
        try:
            s.settimeout(max(0.01, deadline - time.monotonic()))
            s.connect(endpoint)
            if address(s.getpeername()[0]) != address(endpoint[0]):
                raise Denied("Unexpected network peer")
            return s
        except OSError:
            s.close()
            if time.monotonic() >= deadline:
                break
        except BaseException:
            s.close()
            raise
    raise Denied("Direct connection failed. Proxies are disabled.")


def direct(url, check, account, limit=2 * MIB):
    u = urlsplit(clean(url))
    tls = u.scheme == "https"
    port = 443 if tls else 80
    sock = connect(u.hostname, port, 15)
    conn = http.client.HTTPConnection(u.hostname, port, timeout=15)
    try:
        if tls:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
        conn.sock = sock
        conn.auto_open = False
        path = urlunsplit(("", "", u.path, u.query, ""))
        conn.request(
            "GET",
            path,
            headers={
                "Host": u.netloc,
                "User-Agent": AGENT,
                "Accept-Encoding": "identity",
                "Connection": "close",
            },
        )
        with conn.getresponse() as reply:
            headers = {k.lower(): v for k, v in reply.getheaders()}
            if not 200 <= reply.status < 300:
                return Response(reply.status, headers, b"")
            encoding = headers.get("content-encoding", "identity").strip().lower()
            if encoding not in ("identity", "gzip"):
                raise Denied("Unsupported encoding")
            decoder = zlib.decompressobj(31) if encoding == "gzip" else None
            result = bytearray()
            transferred = 0
            while True:
                check()
                part = reply.read1(32768)
                if not part:
                    break
                transferred += len(part)
                value = decoder.decompress(part, limit + 1 - len(result)) if decoder else part
                account(len(part), len(value))
                result.extend(value)
                if max(transferred, len(result)) > limit:
                    raise Denied("Response too large")
            if reply.length or (decoder and (not decoder.eof or decoder.unused_data)):
                raise Denied("Incomplete response")
            return Response(reply.status, headers, bytes(result))
    finally:
        conn.close()
        sock.close()


class Network:
    def __init__(
        self, pages, stop, event, *, request=direct, clock=time.monotonic, sleep=time.sleep
    ):
        self.request, self.stop, self.event = request, stop, event
        self.clock, self.sleep = clock, sleep
        self.remaining = 2 * pages + 10
        self.deadline = clock() + self.remaining * 16 + 30
        self.delay = 1
        self.last = None
        self.robots = {}
        self.received = self.decoded = 0
        self.cap = 20 * MIB

    def check(self):
        if self.stop():
            raise Halt("Stopped")
        if self.clock() >= self.deadline:
            raise Halt("Time limit")

    def account(self, raw, decoded):
        self.received += raw
        self.decoded += decoded
        if max(self.received, self.decoded) > self.cap:
            raise Halt(f"{self.cap // MIB} MiB transfer limit")

    def get(self, url, on_attempt=None, **extra):
        self.check()
        if self.remaining <= 0:
            raise Halt("Request limit")
        if self.last is not None:
            while (wait := self.last + self.delay - self.clock()) > 0:
                self.check()
                self.sleep(min(wait, 0.2))
        self.check()
        if on_attempt is not None:
            on_attempt()
        self.remaining -= 1
        self.last = self.clock()
        self.event(url, self)
        try:
            reply = self.request(url, self.check, self.account, **extra)
        except (OSError, http.client.HTTPException, ValueError, zlib.error) as exc:
            raise Denied("Direct request failed or address was blocked") from exc
        if reply.status == 429 or reply.status == 503:
            raise Halt("Server busy. Retry later.")
        return reply

    def policy(self, url):
        base = origin(url)
        if base not in self.robots:
            target = base + "/robots.txt"
            for _ in range(6):
                try:
                    reply = self.get(target)
                except Denied as exc:
                    raise Halt("Unable to confirm website policy.") from exc
                if reply.status not in REDIRECT:
                    break
                target = clean(urljoin(target, reply.headers.get("location", "")))
                if origin(target) != base and not upgrade(base, target):
                    raise Halt("Cannot verify robots rules on this host.")
            rules = RobotFileParser()
            if reply.status in (404, 410):
                rules.allow_all = True
            elif reply.status == 200:
                try:
                    raw = reply.body.decode("utf-8-sig")
                except UnicodeError as exc:
                    raise Halt("Unreadable robots rules.") from exc
                if raw.lstrip().startswith("<"):
                    raise Halt("Unexpected robots response")
                rules.parse(raw.splitlines())
            else:
                raise Halt("Website refused or could not provide robots rules.")
            self.robots[base] = rules
        rules = self.robots[base]
        if not rules.can_fetch(AGENT, url):
            raise RobotsDenied(url)
        delay = rules.crawl_delay(AGENT) or 1
        rate = rules.request_rate(AGENT)
        if rate:
            delay = max(delay, rate.seconds / max(rate.requests, 1))
        if delay > 60:
            raise Halt("Site requires a longer delay. Import a file instead.")
        if delay > self.delay:
            self.deadline += (delay - self.delay) * self.remaining
            self.delay = delay
            self.event(url, self)  # Publish the new wait before starting it.

    def page(self, url, seed, on_attempt=None, **extra):
        for hop in range(6):
            self.policy(url)
            reply = self.get(url, on_attempt if hop == 0 else None, **extra)
            if reply.status not in REDIRECT:
                if not 200 <= reply.status < 300:
                    raise Denied(f"HTTP {reply.status}")
                return url, reply
            if hop == 5 or not reply.headers.get("location"):
                raise Denied("Invalid redirect chain")
            target = clean(urljoin(url, reply.headers["location"]))
            if url.startswith("https:") and target.startswith("http:"):
                raise Denied("HTTPS downgrade")
            if origin(url) != origin(target) and not (seed and upgrade(url, target)):
                raise Redirect(target)
            url = target
