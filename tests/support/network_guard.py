# tests/support/network_guard.py
"""Keep the test suite off the internet (audit D01).

Two webapp tests used to reach the real Yahoo Finance through the default
``QuoteService``: the suite then depended on the network, took about 30 s
instead of a few, and one test failed offline. Every test now runs with
outbound connections refused, except to this machine (loopback) and over
Unix sockets. Code that swallows connection errors -- the quote fetcher
does -- then just sees no answer, which is what a test should rely on.
"""
import ipaddress
import socket


class NetworkBlockedInTests(ConnectionRefusedError):
    """A test tried to open a connection to another machine."""


def _is_local(address) -> bool:
    if not isinstance(address, tuple) or not address:
        return True  # AF_UNIX path or another family: never the internet
    host = address[0]
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False  # a host name other than localhost


def install(monkeypatch) -> None:
    """Refuse non-loopback ``connect``/``connect_ex`` for one test."""
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def _refuse(address):
        raise NetworkBlockedInTests(
            f"Test tried to connect to {address!r}; the suite runs offline. "
            "Inject a fake (quote_service=, fetch_statement, fx_provider=)."
        )

    def guarded_connect(self, address, *args, **kwargs):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(address):
            _refuse(address)
        return original_connect(self, address, *args, **kwargs)

    def guarded_connect_ex(self, address, *args, **kwargs):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(address):
            _refuse(address)
        return original_connect_ex(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
