import gzip
import io
import socket
from pathlib import Path
from random import Random
import ssl
import subprocess
import threading
from urllib.parse import urlsplit

import pytest
from duplo import desktop_scrape as ds, site_contract as sc, site_transport as st
from mcloop import worker_identity

CFG = dict(url="https://example.org/", mode="deep", role="docs", pages=15, depth=0)


def exercise(graph, *, delay=1, stop=lambda: False, requests=None, **settings):
    seen = []
    now = [0.0]

    def fetch(url, check, account):
        if requests is not None:
            requests.append(url)
        if url.endswith("/robots.txt"):
            return st.Response(
                200, {}, f"User-agent: *\nCrawl-delay: {delay}\nDisallow: /blocked".encode()
            )
        seen.append(url)
        now[0] += 1.3
        entry = graph.get(urlsplit(url).path, [])
        if isinstance(entry, st.Response):
            return entry
        text = "<h1>Title</h1><p>Body</p>" + "".join(
            f'<a href="{path}">{path}</a>' for path in entry
        )
        account(len(text), len(text))
        return st.Response(200, {"content-type": "text/html"}, text.encode())

    result = ds.crawl(
        dict(CFG, **settings),
        stop,
        lambda p: None,
        request=fetch,
        clock=lambda: now[0],
        sleep=lambda n: now.__setitem__(0, now[0] + n),
    )
    return result, seen


def test_order_and_limits():
    graph = {
        "/": ["/docs/a", "/docs/b", "/plain", "/docs/expressions", "https://external.org/docs"],
        "/docs/b": ["/docs/c", "/"],
    }
    for kwargs, count in [({}, 6), ({"pages": 3}, 3), ({"depth": 1}, 5), ({"mode": "shallow"}, 1)]:
        result, seen = exercise(graph, **kwargs)
        assert [urlsplit(url).path for url in seen] == [
            "/",
            "/docs/a",
            "/docs/b",
            "/plain",
            "/docs/expressions",
            "/docs/c",
        ][:count]
        assert result["progress"]["usable"] == count
    result, seen = exercise(
        {"/": ["/missing", "/blocked", "/extra"], "/missing": st.Response(404, {}, b"")}, pages=3
    )
    assert [urlsplit(x).path for x in seen] == ["/", "/missing", "/extra"]
    assert result["progress"]["attempts"] == 3
    assert result["progress"]["failed"] == result["progress"]["skipped"] == 1
    assert (
        dict(url=CFG["url"] + "blocked", reason="Disallowed by robots rules") in result["issues"]
    )
    assert result["state"] == "partial"
    assert exercise({}, stop=lambda: True)[0]["state"] == "stopped"


@pytest.mark.parametrize("cap", [1, 15, 50, 100])
def test_clock(cap):
    result, seen = exercise({"/": [f"/page{i}" for i in range(99)]}, delay=5, pages=cap)
    assert len(seen) == cap


def test_redirects():
    graph = {
        "/": st.Response(302, {"location": "https://example.org/article"}, b""),
        "/article": ["next"],
    }
    assert exercise(graph, url="http://example.org/")[1][-1] == "https://example.org/next"
    graph["/"] = st.Response(301, {"location": "https://www.example.org/article"}, b"")
    result, seen = exercise(graph)
    assert result["state"] == "redirect" and seen == [CFG["url"]]
    assert exercise(graph, url=result["destination"])[1][-1] == "https://www.example.org/next"
    graph["/"] = st.Response(301, {"location": "http://example.org/path"}, b"")
    assert exercise(graph)[0]["state"] == "failed"


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/test",
        "http://host",
        "http://x.local/",
        "https://a:b@example.org/",
        "http://[::ffff:127.0.0.1]",
        "http://[64:ff9b::abcd:ef01]",
        "http://100.64.0.1",
        "http://224.1.1.1",
        "http://127.0.0.1",
        "https://example.org/?api_key=abc",
        "http://169.254.169.254/",
    ],
)
def test_bad_address(url):
    with pytest.raises(ValueError):
        sc.clean(url)


def test_mixed_dns_refused(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [(2, 1, 0, "", (x, 443)) for x in ("1.1.1.1", "127.0.0.1")],
    )
    monkeypatch.setattr(socket, "socket", lambda *a: pytest.fail("unsafe connect"))
    with pytest.raises(ValueError):
        st.connect("example.org", 443, 1)


def test_extraction():
    for charset, word in [("windows-1252", "crème"), ("shift_jis", "資料")]:
        body = f'<meta charset="{charset}"><h1>One</h1><h2>Two</h2><p>{word}</p><script>ignore</script><pre>  code</pre>'.encode(
            charset
        )
        page, _ = ds.parse_page(
            CFG["url"], st.Response(200, {"content-type": "text/html"}, body), 0
        )
        assert word in page["text"] and "ignore" not in page["text"]
        assert page["blocks"][-1]["heading"] == "One / Two"
        assert not page["lossy"]
    assert ds.decode(b"\xff", "")[2]


def test_schema():
    packet = dict(
        protocol=1,
        build=worker_identity.manifest(Path(__file__).resolve().parents[3], None, None),
        operation="scrape-selftest",
    )
    assert ds.run(packet, None, None)["state"] == "simulated"
    for field in ("transport", "url", "loopback", "fixture"):
        with pytest.raises(ValueError):
            ds.run(dict(packet, **{field: True}), None, None)
        with pytest.raises(ValueError):
            sc.options(dict(CFG, **{field: True}))


@pytest.mark.parametrize("host", ["example.org", "mismatch.invalid"])
def test_direct_socket_and_tls(tmp_path, monkeypatch, host):
    # Only the test process supplies a loopback endpoint and a private CA.
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-x509",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=example.org",
            "-addext",
            "subjectAltName=DNS:example.org",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    client = ssl.create_default_context(cafile=str(cert))
    monkeypatch.setattr(ssl, "create_default_context", lambda: client)
    monkeypatch.setenv("HTTPS_PROXY", "https://unreachable.invalid")
    monkeypatch.setattr("urllib.request.getproxies", lambda: pytest.fail("used system proxy"))
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(4)
        endpoint = listener.getsockname()
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 0, "", endpoint)])
        monkeypatch.setattr(st, "address", lambda host: host)
        requests = []

        def serve():
            try:
                tls = server.wrap_socket(listener.accept()[0], server_side=True)
            except ssl.SSLError:
                if host == "example.org":
                    raise
                return
            with tls as conn:
                requests.append(conn.recv(4096))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ntest")

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            if host == "example.org":
                assert st.direct(CFG["url"], lambda: None, lambda *args: None).body == b"test"
                assert b"Host: example.org" in requests[0]
            else:
                with pytest.raises(ssl.SSLCertVerificationError, match="mismatch"):
                    st.direct(f"https://{host}/", lambda: None, lambda *args: None)
                assert not requests
        finally:
            thread.join(5)
            assert not thread.is_alive()


def test_limits_policy_and_character_conflicts():
    result, seen = exercise({"/": ["/page?p=" + str(i) for i in range(15)]})
    assert len(seen) == 9
    assert result["issues"][0]["reason"] == "Query variation limit"
    page, _ = ds.parse_page(
        CFG["url"],
        st.Response(
            200,
            {"content-type": "text/html; charset=utf-8"},
            b"<meta charset=shift_jis><pre>a\r\nb</pre>",
        ),
        0,
    )
    assert page["conflict"] and page["text"] == "a\nb"
    with pytest.raises(ValueError):
        sc.clean("http://0x7f.1/")


@pytest.mark.parametrize("status", [401, 403, 429, 503, 500])
def test_policy_error_never_dials_content(status):
    visited = []

    def request(url, check, account):
        visited.append(url)
        return st.Response(status, {}, b"")

    result = ds.crawl(CFG, lambda: False, lambda p: None, request=request)
    assert result["state"] == "failed" and visited == [CFG["url"] + "robots.txt"]


def test_cancellation_while_waiting():
    seen = []

    def request(url, check, account):
        seen.append(url)
        return st.Response(200, {}, b"User-agent: *\nCrawl-delay: 5")

    events = []
    result = ds.crawl(
        CFG, lambda: any(e["delay"] == 5 for e in events), events.append, request=request
    )
    assert result["state"] == "stopped" and len(seen) == 1


def test_robots_skip_without_false_partial_and_after_redirect():
    result, seen = exercise({"/": ["/blocked", "/extra"]}, pages=2)
    assert result["state"] == "complete"
    assert seen == [CFG["url"], CFG["url"] + "extra"]
    assert result["progress"]["attempts"] == 2
    assert result["progress"]["skipped"] == 1
    result, seen = exercise(
        {"/": ["/first", "/extra"], "/first": st.Response(302, {"location": "/blocked"}, b"")},
        pages=2,
    )
    assert seen == [CFG["url"], CFG["url"] + "first"]
    assert result["progress"]["attempts"] == 2
    assert result["progress"]["skipped"] == 1 and result["progress"]["remaining"] == 1
    assert result["issues"][0]["url"].endswith("/blocked")
    result, seen = exercise({}, url=CFG["url"] + "blocked")
    assert not seen and not result["progress"]["attempts"]
    assert result["state"] == "failed" and result["progress"]["skipped"] == 1


def test_diagnostics_are_sampled_and_rejected_addresses_are_private():
    result, _ = exercise({"/": [f"https://other.invalid/{i}" for i in range(120)]})
    assert result["progress"]["skipped"] == 120 and len(result["issues"]) == 80
    result, _ = exercise({"/": ["/private?token=redacted-value"]})
    assert result["progress"]["skipped"] == 1
    assert result["issues"] == [dict(url="", reason="Unsupported address")]
    assert "redacted-value" not in repr(result["issues"])


def test_unsupported_addresses_share_one_example_per_crawl():
    outside = "https://other.invalid/docs"
    anonymous = dict(url="", reason="Unsupported address")
    named = dict(url=outside, reason="Separate site")
    result, _ = exercise({"/": ["tel:123"] * 100 + [outside]})
    assert result["progress"]["skipped"] == 101
    assert result["issues"] == [anonymous, named]

    # Reset on a new crawl, but retain the sample across pages within it.
    result, _ = exercise(
        {"/": ["tel:123", "/next"], "/next": ["/private?token=hidden", outside, "/later"]},
        pages=2,
    )
    assert result["progress"]["skipped"] == 3
    assert result["progress"]["remaining"] == 1
    assert result["issues"] == [
        anonymous,
        named,
        dict(url=CFG["url"] + "later", reason="Not visited"),
    ]


@pytest.mark.parametrize("hops", [5, 6])
def test_redirect_limit_is_independent_of_attempts(hops):
    graph = {
        ("/" if not n else f"/{n}"): st.Response(302, {"location": f"/{n + 1}"}, b"")
        for n in range(hops)
    }
    result, seen = exercise(graph, pages=1)
    assert len(seen) == 6 and result["progress"]["attempts"] == 1
    if hops == 5:
        assert result["pages"][0]["url"].endswith("/5")
    else:
        assert result["state"] == "failed" and "redirect" in result["issues"][0]["reason"]


@pytest.mark.parametrize("pages,usable", [(3, 2), (4, 3)])
def test_request_ceiling_includes_robots_and_redirects(pages, usable):
    # One policy request, then five, six and six requests for three pages.
    # P=3 stops mid-redirect. P=4 finishes page three but cannot start page four.
    graph = {}
    paths = ["/robots.txt"]
    for start, hops, child in [("/", 4, "/a"), ("/a", 5, "/b"), ("/b", 5, "/c")]:
        chain = [start] + [f"{start}{i}" for i in range(1, hops + 1)]
        paths.extend(chain)
        for src, dest in zip(chain, chain[1:]):
            graph[src] = st.Response(302, {"location": dest}, b"")
        graph[chain[-1]] = [child]

    requests = []
    result, _ = exercise(graph, pages=pages, requests=requests)
    limit = 2 * pages + 10
    assert len(requests) == limit
    assert [urlsplit(url).path for url in requests] == paths[:limit]
    assert result["state"] == "partial" and result["reason"] == "Request limit"
    assert result["progress"]["attempts"] == 3
    assert result["progress"]["usable"] == usable
    if pages == 4:
        assert result["progress"]["remaining"] == 1
        assert result["issues"] == [dict(url=CFG["url"] + "c", reason="Not visited")]
    else:
        assert result["progress"]["remaining"] == 0


@pytest.mark.parametrize("location", ["/rules", "https://outside.invalid/rules", "/robots.txt"])
def test_robots_redirect_policy(location):
    visited = []
    now = [0.0]

    def request(url, check, account):
        visited.append(url)
        if url.endswith("/robots.txt"):
            return st.Response(302, {"location": location}, b"")
        assert url == CFG["url"] + "rules"
        return st.Response(200, {}, b"User-agent: *\nDisallow: /")

    result = ds.crawl(
        CFG,
        lambda: False,
        lambda p: None,
        request=request,
        clock=lambda: now[0],
        sleep=lambda n: now.__setitem__(0, now[0] + n),
    )
    assert result["state"] == "failed"
    assert visited == [CFG["url"] + "robots.txt"] * (6 if location == "/robots.txt" else 1) + (
        [CFG["url"] + "rules"] if location == "/rules" else []
    )
    assert result["progress"]["attempts"] == 0


def stream(monkeypatch, body, encoding, network):
    # The HTTP parser, read loop, decoder and budget are production code.
    class Connection:
        def makefile(self, mode):
            return io.BytesIO(
                (
                    f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n"
                    f"Content-Encoding: {encoding}\r\n\r\n"
                ).encode()
                + body
            )

        def sendall(self, data):
            pass

        def close(self):
            pass

    monkeypatch.setattr(st, "connect", lambda *args: Connection())
    return st.direct("http://example.org/", network.check, network.account)


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_response_limit(monkeypatch, encoding):
    network = st.Network(15, lambda: False, lambda *a: None)
    encode = gzip.compress if encoding == "gzip" else lambda x: x
    raw = b"x" * (2 * st.MIB)
    assert stream(monkeypatch, encode(raw), encoding, network).body == raw
    with pytest.raises(st.Denied, match="too large"):
        stream(monkeypatch, encode(raw + b"x"), encoding, network)


def test_gzip_expansion_stops_at_response_limit(monkeypatch):
    network = st.Network(15, lambda: False, lambda *a: None)
    # More than the response limit in one compressed chunk, below the job limit.
    body = gzip.compress(b"x" * (4 * st.MIB))
    with pytest.raises(st.Denied, match="too large"):
        stream(monkeypatch, body, "gzip", network)
    # Refusing after decompressing the entire chunk would still raise above.
    assert network.decoded <= 2 * st.MIB + 1


def test_gzip_limit_includes_previously_decoded_chunks(monkeypatch):
    # An incompressible prefix fills a wire read before the highly compressed tail.
    body = gzip.compress(Random(0).randbytes(40 * 1024) + b"x" * (4 * st.MIB))
    network = st.Network(15, lambda: False, lambda *a: None)
    chunks = []
    account = network.account

    def observe(raw, decoded):
        chunks.append(decoded)
        account(raw, decoded)

    monkeypatch.setattr(network, "account", observe)
    with pytest.raises(st.Denied, match="too large"):
        stream(monkeypatch, body, "gzip", network)
    assert len(chunks) >= 2 and chunks[0] > 0
    assert network.decoded == 2 * st.MIB + 1


@pytest.mark.parametrize("compressed", [True, False])
def test_job_limit(monkeypatch, compressed):
    network = st.Network(15, lambda: False, lambda *a: None)
    raw = b"a" * (2 * st.MIB)
    for _ in range(10):
        stream(
            monkeypatch,
            gzip.compress(raw) if compressed else raw,
            "gzip" if compressed else "identity",
            network,
        )
    assert network.decoded == 20 * st.MIB
    assert network.received <= network.decoded
    with pytest.raises(st.Halt, match="transfer limit"):
        stream(monkeypatch, b"b", "identity", network)
    # Exercise the wire limit separately, even when decoding is smaller.
    network = st.Network(15, lambda: False, lambda *a: None)
    network.account(20 * st.MIB, 1)
    with pytest.raises(st.Halt, match="transfer limit"):
        network.account(1, 0)


def test_stop_mid_body(monkeypatch):
    network = st.Network(15, lambda: network.received > 0, lambda *a: None)
    with pytest.raises(st.Halt, match="Stopped"):
        stream(monkeypatch, b"x" * st.MIB, "identity", network)
    assert 0 < network.received < st.MIB


def test_dependencies_checked_before_network(monkeypatch):
    monkeypatch.setattr("importlib.metadata.version", lambda name: "0.1")
    monkeypatch.setattr(ds, "timed_request", lambda *args: pytest.fail("unexpected request"))
    with pytest.raises(ValueError, match="dependencies"):
        ds.run(
            dict(
                protocol=1,
                operation="scrape",
                settings=CFG,
                build=worker_identity.manifest(Path(__file__).resolve().parents[3], None, None),
            ),
            lambda: False,
            lambda p: None,
        )
