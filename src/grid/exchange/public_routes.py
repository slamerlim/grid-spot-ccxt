"""Process-wide rotation for credential-free public REST requests only."""

from __future__ import annotations

import itertools
import stat
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp_socks import ProxyConnectionError, ProxyConnector, ProxyError

from grid.exchange.models import Failure, ReadError

SYSTEM_POOL = Path("/root/cn_proxy_new")
ROUTE_ERRORS = (
    TimeoutError,
    aiohttp.ClientConnectionError,
    aiohttp.ClientHttpProxyError,
    ConnectionError,
    ProxyError,
    ProxyConnectionError,
)


@lru_cache(maxsize=16)
def _routes(
    path: Path, stamp: tuple[int, ...], extras: tuple[str, ...]
) -> tuple[tuple[str, ...], itertools.count[int]]:
    addresses = []
    for address in extras:
        parsed = urlsplit(address)
        if (
            parsed.scheme not in ("http", "https")
            or parsed.path
            or parsed.query
            or parsed.fragment
            or not parsed.hostname
            or not parsed.port
            or parsed.username is not None
        ):
            raise ValueError("invalid public proxy")
        addresses.append(address)
    if stamp:
        for raw in path.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            p = urlsplit(raw)
            if (
                p.scheme not in {"socks5", "socks5h", "http", "https"}
                or not p.hostname
                or not p.port
                or p.path
                or p.query
                or p.fragment
                or len(raw) > 1024
                or any(x.isspace() for x in raw)
                or (p.scheme in {"http", "https"} and p.username is not None)
            ):
                raise ValueError("invalid public proxy entry")
            addresses.append(raw.replace("socks5h://", "socks5://", 1))
    if not addresses:
        raise ValueError("public REST requires a nonempty proxy pool")
    return tuple(dict.fromkeys(addresses)), itertools.count()


def next_proxy(extras: Sequence[str] = ()) -> str:
    """Never interpret missing or invalid proxy configuration as a route outage."""
    try:
        try:
            s = SYSTEM_POOL.lstat()
        except FileNotFoundError:
            stamp: tuple[int, ...] = ()
        else:
            if not stat.S_ISREG(s.st_mode) or s.st_size > 4 * 1024 * 1024 or s.st_mode & 0o077:
                raise ValueError("invalid proxy inventory file")
            stamp = (s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns, s.st_size)
        routes, index = _routes(SYSTEM_POOL, stamp, tuple(extras))
        return routes[next(index) % len(routes)]
    except (ValueError, OSError, UnicodeError):
        raise ReadError(Failure.POLICY) from None


def first_route(host: str, extras: Sequence[str]) -> str | None:
    """Use verified direct public origins, otherwise rotate proxies."""
    if host in ("open-api.bingx.com", "api.kucoin.com", "sapi.xt.com"):
        return None
    route = next_proxy(extras)
    if not route:
        raise ReadError(Failure.POLICY)
    return route


def connector(route: str | None) -> tuple[aiohttp.TCPConnector, str | None]:
    # SOCKS authentication belongs to the connector. Neither the route nor
    # its credentials enter CCXT, exchange URLs, headers, logs or journals.
    if route is not None and route.startswith("socks5://"):
        try:
            return ProxyConnector.from_url(route, rdns=True, force_close=True, limit=1), None
        except ValueError:
            raise ReadError(Failure.POLICY) from None
    return aiohttp.TCPConnector(force_close=True, limit=1), route
