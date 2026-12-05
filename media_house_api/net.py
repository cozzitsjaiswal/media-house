"""Resolve the client address used as a throttling key.

Behind a reverse proxy every visitor arrives from the proxy's TCP address. If
the sign-in limiter keyed on that peer address, one visitor's failed guesses
would lock out every other visitor. ``MEDIA_HOUSE_TRUSTED_PROXIES`` lists the
proxies the deployment controls (comma-separated IPs or CIDR networks).

``X-Forwarded-For`` is honoured only when the direct peer is one of those
trusted proxies. The header is then walked right to left, skipping trusted
hops; the first untrusted address is the client the proxy chain vouches for.
A missing header, a malformed hop, an untrusted peer, or a chain made entirely
of trusted proxies all fall back to the TCP peer address, so the key is never
taken from a value an untrusted client chose.
"""

from __future__ import annotations

import ipaddress
from typing import Iterable

from media_house.errors import ValidationError

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def parse_trusted_proxies(value: str) -> tuple[IPNetwork, ...]:
    """Parse ``MEDIA_HOUSE_TRUSTED_PROXIES``; reject unknown entries at startup."""
    networks: list[IPNetwork] = []
    for raw in value.replace(",", " ").split():
        try:
            networks.append(ipaddress.ip_network(raw, strict=False))
        except ValueError as exc:
            raise ValidationError(
                "MEDIA_HOUSE_TRUSTED_PROXIES contains an invalid address or network: "
                f"{raw!r}"
            ) from exc
    return tuple(networks)


def _as_address(value: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_trusted(value: str, networks: tuple[IPNetwork, ...]) -> bool:
    address = _as_address(value)
    return address is not None and any(address in network for network in networks)


def resolve_client_ip(request: object, trusted_proxies: Iterable[IPNetwork]) -> str:
    """Return the address to throttle: the client, or the peer when unknown."""
    networks = tuple(trusted_proxies)
    client = getattr(request, "client", None)
    peer = getattr(client, "host", None) if client is not None else None
    if not peer:
        return "unknown"
    if not networks or not _is_trusted(peer, networks):
        return peer

    headers = getattr(request, "headers", None)
    forwarded = headers.get("x-forwarded-for", "") if headers is not None else ""
    hops = [part.strip() for part in forwarded.split(",") if part.strip()]
    for hop in reversed(hops):
        address = _as_address(hop)
        if address is None:
            # A malformed chain is not authoritative; stay with the peer.
            return peer
        if not _is_trusted(str(address), networks):
            return str(address)
    # Every hop is a trusted proxy (or the header is empty): use the peer.
    return peer
