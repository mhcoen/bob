import socket
from pathlib import Path
import ssl
import subprocess
import threading
from urllib.parse import urlsplit

import pytest
from duplo import desktop_scrape as ds, site_contract as sc, site_transport as st
from mcloop import worker_identity

CFG = dict(url="https://example.org/", mode="deep", role="docs", pages=15, depth=0)


def exercise(graph, *, delay=1, stop=lambda: False, **settings):
    seen = []
    now = [0.0]

    def fetch(url, check, account):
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
    assert len(seen) == 2 and result["progress"]["failed"] == 2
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


def test_direct_socket_and_tls(tmp_path, monkeypatch):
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
            with server.wrap_socket(listener.accept()[0], server_side=True) as conn:
                requests.append(conn.recv(4096))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ntest")

        thread = threading.Thread(target=serve)
        thread.start()
        assert st.direct(CFG["url"], lambda: None, lambda *args: None).body == b"test"
        thread.join()
        assert b"Host: example.org" in requests[0]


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
