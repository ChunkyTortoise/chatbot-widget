import pytest
from starlette.requests import HTTPConnection

from api.client_address import client_address
from api.config import settings


def _address(monkeypatch, peer, forwarded=(), hops=0):
    monkeypatch.setitem(vars(settings), "trusted_proxy_hops", hops)
    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded]
    client = (peer, 1) if peer else None
    return client_address(
        HTTPConnection({"type": "http", "headers": headers, "client": client})
    )


@pytest.mark.parametrize(
    "peer, forwarded, hops, expected",
    [
        ("203.0.113.7", ["1.1.1.1"], 0, "203.0.113.7"),
        ("10.0.0.1", ["1.1.1.1, 203.0.113.7"], 1, "203.0.113.7"),
        ("10.0.0.1", ["1.1.1.1", "203.0.113.7"], 1, "203.0.113.7"),
        ("10.0.0.1", ["1.1.1.1, 203.0.113.7, 10.0.0.2"], 2, "203.0.113.7"),
        ("10.0.0.1", ["203.0.113.7:4711"], 1, "203.0.113.7"),
        # Fewer entries than proxies, or an unusable one: the connecting address.
        ("10.0.0.1", ["203.0.113.7"], 2, "10.0.0.1"),
        ("10.0.0.1", [], 1, "10.0.0.1"),
        ("10.0.0.1", ["not-an-address"], 1, "10.0.0.1"),
        # One network block counts as one caller.
        ("2001:db8:1:2:aaaa::1", [], 0, "2001:db8:1:2::/64"),
        ("10.0.0.1", ["[2001:db8:1:2:bbbb::9]:443"], 1, "2001:db8:1:2::/64"),
        ("::ffff:203.0.113.7", [], 0, "203.0.113.7"),
        (None, [], 0, "unknown"),
    ],
)
def test_client_address(monkeypatch, peer, forwarded, hops, expected):
    assert _address(monkeypatch, peer, forwarded, hops) == expected


def test_a_server_that_reports_no_host():
    scope = {"type": "http", "headers": [], "client": (None, 0)}
    assert client_address(HTTPConnection(scope)) == "unknown"
