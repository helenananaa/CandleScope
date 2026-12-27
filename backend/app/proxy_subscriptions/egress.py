"""Compare public egress addresses for draft routes, without returning or persisting IPs."""
from __future__ import annotations

import asyncio
import ipaddress

import aiohttp


async def _probe(session, proxy: str):
    if not proxy:
        return None
    try:
        async with session.get("https://api64.ipify.org", proxy=proxy, allow_redirects=False) as response:
            if response.status != 200:
                return None
            body = bytearray()
            async for chunk in response.content.iter_chunked(64):
                body.extend(chunk)
                if len(body) > 64:
                    return None
            text = body.decode("ascii").strip()
            if "%" in text:
                return None
            address = ipaddress.ip_address(text)
            address = getattr(address, "ipv4_mapped", None) or address
            return address if address.is_global and not address.is_multicast else None
    except (aiohttp.ClientError, OSError, ValueError, TimeoutError):
        # A failed proxy must never fall back to the machine's own connection.
        return None


async def detect_egress_groups(routes: list[dict]) -> list[list[str]]:
    """Only route IDs cross the API. Missing IDs mean the probe failed."""
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=8, connect=5),
        connector=aiohttp.TCPConnector(limit=16),
        cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, auto_decompress=False,
    ) as session:
        addresses = await asyncio.gather(*(_probe(session, r["url"]) for r in routes))
    groups = {}
    for route, address in zip(routes, addresses):
        if address is not None:
            groups.setdefault(address, []).append(route["id"])
    return list(groups.values())
