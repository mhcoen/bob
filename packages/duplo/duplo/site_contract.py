"""Shared, offline validation for website references and their excerpts."""

import hashlib
import ipaddress
import json
import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl, unquote, quote

LIMIT = 4 << 20
PROTOCOL = 1
ROLES = ("product-reference", "docs", "counter-example")


def encoded(obj):
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def address(value):
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip not in ipaddress.ip_network("2000::/3") or ip.sixtofour or ip.teredo:
            raise ValueError("Use a public website.")
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local:
        raise ValueError("Use a public website.")
    return ip


def clean(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or re.search(r"[\x00-\x20\\\x7f]", value)
    ):
        raise ValueError("Enter a complete public URL without spaces.")
    u = urlsplit(value)
    if (
        u.scheme not in ("https", "http")
        or not u.hostname
        or u.username is not None
        or u.port not in (None, 443 if u.scheme == "https" else 80)
        or "%" in u.netloc
    ):
        raise ValueError("Use public HTTP or HTTPS without credentials or custom ports.")
    host = u.hostname.encode("idna").decode().lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if (
            len(host) > 253
            or "." not in host
            or host.endswith((".local", ".localhost", ".internal", ".home.arpa"))
            or re.fullmatch(r"(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+))*", host)
            or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                for part in host.split(".")
            )
        ):
            raise ValueError("Use a public hostname.")
    else:
        address(host)
        if ":" in host:
            host = f"[{host}]"
    if any(
        re.search(
            "auth|code|key|pass|secret|session|sig|token|credential|access|jwt|cookie", key, re.I
        )
        or len(val) > 128
        for key, val in parse_qsl(u.query, keep_blank_values=True, max_num_fields=16)
    ):
        raise ValueError("Remove sensitive query parameters first.")
    if re.search(r"[\x00-\x1f\x7f]", unquote(u.path + u.query)):
        raise ValueError("Invalid address.")
    result = urlunsplit(
        (
            u.scheme,
            host,
            quote(u.path or "/", safe="/!$&'()*+,;=:@%-._~"),
            quote(u.query, safe="!$&'()*+,;=:@/?%-._~"),
            "",
        )
    )
    if len(result) > 2048:
        raise ValueError("Address too long.")
    return result


def options(obj):
    if (
        not isinstance(obj, dict)
        or set(obj) - {"media"} != {"url", "mode", "role", "pages", "depth"}
        or type(obj.get("media", False)) is not bool
        or (obj.get("media") and obj["mode"] == "none")
    ):
        raise ValueError("Choose website settings again.")
    pages, depth = obj["pages"], obj["depth"]
    if (
        obj["role"] not in ROLES
        or obj["mode"] not in ("deep", "shallow", "none")
        or (obj["role"] == "counter-example" and obj["mode"] != "none")
        or type(pages) is not int
        or not 1 <= pages <= 100
        or type(depth) is not int
        or not 0 <= depth <= 5
    ):
        raise ValueError("Check role, reading mode, pages and depth.")
    return dict(obj, url=clean(obj["url"]))


def validate_excerpt(entry):
    site = entry["site"]
    text = entry["text"]
    if (
        not isinstance(site, dict)
        or set(site)
        != {"url", "page", "source", "start", "end", "digest", "extractor", "heading", "role"}
        or type(site["extractor"]) is not int
        or site["extractor"] != 1
        or site["role"] not in ROLES[:2]
        or type(site["page"]) is not int
        or not 0 <= site["page"] < 100
        or type(site["start"]) is not int
        or type(site["end"]) is not int
        or not 0 <= site["start"] < site["end"] <= LIMIT
        or site["end"] - site["start"] != len(text.encode())
        or not isinstance(site["heading"], str)
        or len(site["heading"]) > 300
        or not all(re.fullmatch("[0-9a-f]{32}", x) for x in (site["source"], entry["version"]))
        or site["digest"] != digest(text)
        or site["url"] != clean(site["url"])
        or not text.strip()
    ):
        raise ValueError("Invalid saved website quotation.")
