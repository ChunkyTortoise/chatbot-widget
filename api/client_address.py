"""The caller's network address, as the key for per-address limits."""

from ipaddress import IPv6Address, ip_address, ip_network

from starlette.requests import HTTPConnection

from api.config import settings


def _limit_key(value: str) -> str | None:
    """One key per IPv4 address or IPv6 /64, the block one network usually gets."""
    value = value.strip()
    if value.startswith("["):  # [IPv6]:port
        value = value[1:].partition("]")[0]
    elif value.count(":") == 1:  # IPv4:port
        value = value.partition(":")[0]
    try:
        address = ip_address(value.partition("%")[0])
    except ValueError:
        return None
    if isinstance(address, IPv6Address):
        if address.ipv4_mapped is None:
            return str(ip_network((address, 64), strict=False))
        address = address.ipv4_mapped
    return str(address)


def client_address(connection: HTTPConnection) -> str:
    """The connecting address, or the X-Forwarded-For entry your own proxy wrote.

    Each proxy appends the address it saw on the right, so with N proxies the Nth
    entry from the right is the caller. Entries further left are the caller's text.

    Start uvicorn with --no-proxy-headers: its own handling of this header replaces
    the connecting address before the API sees it.
    """
    peer = (connection.client.host if connection.client else None) or ""
    hops = settings.trusted_proxy_hops
    if hops:
        entries = ",".join(connection.headers.getlist("x-forwarded-for")).split(",")
        if len(entries) >= hops and (key := _limit_key(entries[-hops])):
            return key
    return _limit_key(peer) or "unknown"
