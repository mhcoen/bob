"""Read public website material into a private, bounded desktop job."""

from __future__ import annotations

import codecs
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
from urllib.parse import urlsplit
from bs4 import BeautifulSoup, NavigableString, Comment

from . import fetcher
from .site_contract import LIMIT, PROTOCOL, clean, digest, encoded, options
from .site_transport import Denied, Halt, Network, Redirect, Response, RobotsDenied, direct, origin


def decode(body, content_type):
    candidates = [content_type, body[:4096].decode("ascii", "ignore")]
    for value in candidates:
        match = re.search(r"""charset\s*=\s*["']?([a-zA-Z0-9._-]{1,40})""", value, re.I)
        if match:
            try:
                charset = codecs.lookup(match[1]).name
                if charset not in {"utf-7", "unicode-escape", "raw-unicode-escape"}:
                    return body.decode(charset), charset, False
            except (ValueError, LookupError):
                pass
            return body.decode("utf-8", "replace"), "unknown", True
    try:
        return body.decode("utf-8-sig"), "utf-8", False
    except UnicodeError:
        return body.decode("utf-8", "replace"), "utf-8", True


def blocks(html):
    """Canonical extracted text and UTF-8 ranges. Keep code and table rows readable."""
    soup = BeautifulSoup(html, "lxml")
    title = soup.title.get_text(" ", strip=True)[:180] if soup.title else ""
    for node in soup.select(
        "head,script,style,nav,noscript,footer,header,aside,template,svg,iframe,[hidden]"
    ):
        node.decompose()
    body = bytearray()
    spans = []
    headings = {}
    last = None
    for node in soup.descendants:
        if not isinstance(node, NavigableString) or isinstance(node, Comment) or not node.strip():
            continue
        parent = node.find_parent(
            [
                "pre",
                "tr",
                "p",
                "li",
                "div",
                "h1",
                "h2",
                "h3",
                "h4",
                "h5",
                "h6",
                "blockquote",
                "body",
            ]
        )
        if parent is None:
            continue
        name = parent.name
        if parent is not last:
            if re.fullmatch(r"h[1-6]", name):
                headings = {k: v for k, v in headings.items() if k < name}
                headings[name] = parent.get_text(" ", strip=True)[:120]
            if body:
                body.extend(b"\n")
            spans.append(
                dict(start=len(body), kind=name, heading=" / ".join(headings.values())[:300])
            )
            last = parent
        elif name != "pre":
            body.extend(b" | " if name == "tr" else b" ")
        body.extend((str(node) if name == "pre" else " ".join(node.split())).encode())
        if len(body) > LIMIT or len(spans) > 10000:
            raise Denied("Too many page blocks")
    return title, body.decode(), spans


def parse_page(url, response, level):
    ct = response.headers.get("content-type", "")
    if not fetcher._is_html_content_type(ct):
        raise Denied("Not an HTML page")
    html, charset, lossy = decode(response.body, ct)
    meta = re.search(
        r"""<meta\b[^>]*?charset\s*=\s*["']?([a-zA-Z0-9._-]{1,40})""", html[:4096], re.I
    )
    conflict = False
    if meta:
        try:
            conflict = codecs.lookup(meta[1]).name != charset
        except LookupError:
            conflict = True
    title, text, spans = blocks(html.replace("\r\n", "\n").replace("\r", "\n"))
    if "\0" in text or not text.strip():
        raise Denied("No readable text. Try importing a file.")
    _, examples, structures = fetcher.page_artifacts(html, url)
    return dict(
        url=url,
        depth=level,
        title=title or urlsplit(url).hostname,
        text=text,
        blocks=spans,
        encoding=charset,
        lossy=lossy,
        conflict=conflict,
        hash=digest(text),
        response=sha256(response.body).hexdigest(),
        fetched=int(time.time()),
        examples=[asdict(x) for x in examples],
        structures=asdict(structures),
    ), html


def crawl(settings, stop, emit, store=None, **network_args):
    cfg = options(settings)
    if cfg["mode"] == "none":
        raise ValueError("Links do not require the reader.")
    seed = cfg["url"]
    deep = cfg["mode"] == "deep"
    cap = cfg["pages"] if deep else 1
    frontier = [(2, seed, 0)]
    seen = {seed}
    variants = {}
    read = set()
    scope = origin(seed)
    report = dict(attempts=0, usable=0, failed=0, skipped=0, bytes=0, depth=0, remaining=0)
    pages = []
    issues = []
    sampled_anonymous = set()
    found = []
    pictures = []
    size = 0
    reason = ""

    def progress(url, net):
        report.update(
            current=url.split("?")[0], bytes=net.received, delay=net.delay, remaining=len(frontier)
        )
        emit(dict(report))

    net = Network(cap, stop, progress, **network_args)

    def issue(url, detail, kind="skipped"):
        report[kind] += 1
        # Count every rejection, but reserve only one example per anonymous reason.
        if not url:
            if detail in sampled_anonymous:
                return
            sampled_anonymous.add(detail)
        if len(issues) < 80:
            issues.append(dict(url=url[:1024], reason=detail))

    try:
        for priority, url, level in fetcher.page_stream(frontier, breadth_first=True):
            net.check()
            if url in read:
                continue
            attempts_before = report["attempts"]
            if attempts_before >= cap:
                frontier.insert(0, (priority, url, level))
                reason = "Page limit reached"
                break

            def charge(depth=level):
                report.update(attempts=report["attempts"] + 1, depth=depth)

            try:
                final, reply = net.page(url, level == 0, charge)
                if not level:
                    scope = origin(final)
                if final in read:
                    issue(url, "Duplicate destination")
                    continue
                seen.add(final)
                read.add(final)
                page, html = parse_page(final, reply, level)
                found.append((final, html))
                size += len(encoded(page)) + 1
                if size > LIMIT:
                    raise Halt("4 MiB snapshot limit")
                pages.append(page)
                report.update(usable=len(pages))
                progress(final, net)
                if not deep:
                    break
                for link, anchor in fetcher.extract_links(html, final):
                    net.check()
                    try:
                        target = clean(link)
                    except (ValueError, UnicodeError):
                        # The rejected address can contain private query material.
                        issue("", "Unsupported address")
                        continue
                    if target in seen:
                        continue
                    if len(seen) >= 1000:
                        issue(final, "Link list limited to 1,000 candidates")
                        break
                    seen.add(target)
                    base = target.partition("?")[0]
                    if "?" in target:
                        variants[base] = variants.get(base, 0) + 1
                        if variants[base] > 8:
                            issue(target, "Query variation limit")
                            continue
                    if origin(target) != scope:
                        issue(target, "Separate site")
                    elif cfg["depth"] and level >= cfg["depth"]:
                        issue(target, "Depth limit")
                    elif not fetcher._is_fetchable_html_url(target):
                        issue(target, "Non-page link")
                    else:
                        frontier.append((fetcher.score_link(target, anchor), target, level + 1))
            except Halt:
                # page_stream already popped this link. A halt before the first
                # content request leaves it unvisited, unlike a halt mid-redirect.
                if report["attempts"] == attempts_before:
                    frontier.insert(0, (priority, url, level))
                raise
            except Redirect as exc:
                if not level:
                    return dict(state="redirect", destination=str(exc), progress=report)
                issue(str(exc), "Separate site")
            except RobotsDenied as exc:
                issue(str(exc), "Disallowed by robots rules")
            except Denied as exc:
                issue(url, str(exc), "failed")
            except (ValueError, LookupError, RecursionError, OverflowError):
                issue(url, "Invalid page or address", "failed")
    except Halt as exc:
        reason = str(exc)
    if cfg.get("media") and store and pages and reason != "Stopped" and not stop():
        from . import site_media

        # Media has its own allowance on top of the pages'.
        net.remaining += 40
        net.deadline += 600
        net.cap += 64 << 20

        def note(url, detail):
            if len(issues) < 80:
                issues.append(dict(url=url[:1024], reason=detail))

        try:
            pictures = site_media.collect(net, found, store, note)
        except Halt as exc:
            reason = reason or str(exc)
    report.update(bytes=net.received, remaining=len(frontier))
    if reason == "Stopped" or stop():
        return dict(state="stopped", progress=report)
    if not pages:
        state = "failed"
    elif reason or report["failed"]:
        state = "partial"
    else:
        state = "complete"
    for _, link, _ in frontier[: max(0, 80 - len(issues))]:
        issues.append(dict(url=link[:1024], reason="Not visited"))
    return dict(
        state=state,
        progress=report,
        pages=pages,
        issues=issues,
        reason=reason,
        origin=scope,
        extractor=1,
        **(dict(pictures=pictures) if cfg.get("media") else {}),
    )


class ReaderUnavailable(ValueError):
    """The local installation cannot run a reader job."""


def reader_dependencies():
    """Check the reader's declared runtime minima before any site access."""
    from importlib.metadata import version
    from packaging.version import Version

    versions = {}
    for name, minimum in (("httpx", "0.27"), ("beautifulsoup4", "4.12"), ("lxml", "5.0")):
        installed = version(name)
        if Version(installed) < Version(minimum):
            raise ReaderUnavailable("Update the Bob reader dependencies.")
        versions[name] = installed
    return versions


def selftest():
    # No caller-controlled page, host, transport or configuration.
    def fixture(url, check, account):
        if url.endswith("/robots.txt"):
            return Response(200, {}, b"User-agent: *\nDisallow: /blocked")
        body = (
            b'<h1>Sample</h1><a href="/docs">Docs</a><a href="/blocked">Blocked</a>'
            if url.endswith("/")
            else b"<h2>Features</h2><p>Sample import</p>"
        )
        account(len(body), len(body))
        return Response(200, {"content-type": "text/html"}, body)

    now = [0.0]
    result = crawl(
        dict(url="https://fixture.invalid/", role="docs", mode="deep", depth=1, pages=4),
        lambda: False,
        lambda p: None,
        request=fixture,
        clock=lambda: now[0],
        sleep=lambda n: now.__setitem__(0, now[0] + n),
    )
    if (
        len(result["pages"]) != 2
        or result["progress"]["failed"] != 0
        or result["progress"]["skipped"] != 1
        or result["progress"]["attempts"] != 2
        or "Sample import" not in result["pages"][1]["text"]
    ):
        raise ValueError("Self-test failed")
    return dict(
        state="simulated",
        pages=2,
        python=sys.version.split()[0],
        dependencies=reader_dependencies(),
    )


def timed_request(url, check, account, limit=None):
    signal.setitimer(signal.ITIMER_REAL, 120 if limit else 15)
    try:
        return direct(url, check, account, **(dict(limit=limit) if limit else {}))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def run(packet, stop, emit, store=None):
    from mcloop import worker_identity

    op = packet["operation"]
    if type(packet["protocol"]) is not int or packet["protocol"] != PROTOCOL:
        raise ValueError("Incompatible website packet.")
    try:
        worker_identity.verify(packet["build"], op)
        reader_dependencies()
    except (ValueError, OSError, ImportError) as exc:
        raise ReaderUnavailable("Check the matching engine and reader dependencies.") from exc
    if op == "scrape-selftest" and set(packet) == {"operation", "protocol", "build"}:
        return selftest()
    if op != "scrape" or set(packet) != {"operation", "protocol", "build", "settings"}:
        raise ValueError("Invalid website packet.")
    try:
        cfg = options(packet["settings"])
    except ValueError:
        return dict(state="failed", reason="Address or website settings refused.", refused=True)
    return crawl(cfg, stop, emit, store=store, request=timed_request)


def worker():
    os.umask(0o077)

    def write(name, data):
        file = Path(name + ".tmp")
        with file.open("xb") as stream:
            stream.write(encoded(data))
            stream.flush()
            os.fsync(stream.fileno())
        file.replace(name)

    def store(name, data):
        file = Path(name + ".tmp")
        with file.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        file.replace(name)

    def timeout(*_):
        raise Halt("Request timed out")

    signal.signal(signal.SIGALRM, timeout)
    try:
        raw = sys.stdin.buffer.read(16385)
        if len(raw) > 16384:
            raise ValueError("Request too large")
        packet = json.loads(raw)
        result = run(packet, Path("stop").exists, lambda p: write("progress", p), store)
    except ReaderUnavailable:
        result = dict(
            state="failed",
            startup=True,
            reason="The website reader could not start. Install the matching Bob engine and dependencies.",
        )
    except Exception:
        result = dict(
            state="failed",
            reason="Reader unavailable. Check the address and matching engine installation.",
        )
    write("result", result)
