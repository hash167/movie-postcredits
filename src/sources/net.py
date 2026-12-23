"""Shared SSRF-safe HTTP helpers and URL/slug utilities."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import unicodedata
from typing import List, Optional
from urllib.parse import urljoin, urlparse

import httpx

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# Wikimedia / Wikidata APIs require a descriptive User-Agent per policy.
WIKI_UA = "MoviePostCreditsBot/2.0 (https://github.com/hash167/movie-postcredits)"


def public_ip(ip: ipaddress._BaseAddress) -> bool:
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def resolved_addrs(host: str) -> List[ipaddress._BaseAddress]:
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return []
    addrs: List[ipaddress._BaseAddress] = []
    for info in infos:
        raw = info[4][0].split("%", 1)[0]
        try:
            addrs.append(ipaddress.ip_address(raw))
        except ValueError:
            return []
    return addrs


def is_public_http_url(url: str) -> bool:
    """True only for http(s) URLs whose host resolves exclusively to public IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        return False
    host = parsed.hostname
    if not host:
        return False
    addrs = resolved_addrs(host)
    return bool(addrs) and all(public_ip(ip) for ip in addrs)


async def async_is_public_http_url(url: str) -> bool:
    """Non-blocking version of is_public_http_url for async callers."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        return False
    host = parsed.hostname
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return public_ip(ip)
    except ValueError:
        pass
    addrs = await asyncio.to_thread(resolved_addrs, host)
    return bool(addrs) and all(public_ip(ip) for ip in addrs)


async def get_public(
    client: httpx.AsyncClient,
    url: str,
    *,
    hops: int = 3,
    headers: Optional[dict] = None,
) -> Optional[httpx.Response]:
    """GET an http(s) URL and refuse private, link-local, or bad redirects."""
    current = url
    for _ in range(hops + 1):
        if not await async_is_public_http_url(current):
            return None
        kwargs = {"headers": headers} if headers else {}
        response = await client.get(current, **kwargs)
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location")
            if not location:
                return None
            current = urljoin(str(response.url), location)
            continue
        return response
    return None


def slugify(text: str) -> str:
    """Turn a movie title into a lowercase hyphenated URL slug."""
    norm = unicodedata.normalize("NFKD", text or "")
    ascii_text = "".join(c for c in norm if not unicodedata.combining(c))
    ascii_text = ascii_text.replace("&", " and ").replace("'", "").replace("\u2019", "")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text).strip("-").lower()
    return re.sub(r"-{2,}", "-", slug)
