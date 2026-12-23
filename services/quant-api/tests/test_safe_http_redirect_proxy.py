"""Public/keyless feed fetchers must not follow redirects or env proxies.

Bare ``urlopen`` follows redirects (https->http downgrade, hop to a
loopback/metadata address) and honours proxy environment variables, so
bytes from a different origin could be labelled and admitted as the
reviewed keyless source, and a spoofed upstream could SSRF internal
services. These tests pin every public fetcher to the fail-closed
``safe_http.open_https_get`` opener and the vendor/macro openers to
proxy-free construction. No sockets are opened.
"""
from urllib.error import URLError
from urllib.request import ProxyHandler, Request

import pytest

from osiris_api import safe_http
from osiris_api.safe_http import NoRedirect, open_https_get


class _Response:
    def __init__(self, url, status=200):
        self._url = url
        self.status = status
        self.closed = False

    def geturl(self):
        return self._url

    def close(self):
        self.closed = True


def _capture_opener(monkeypatch, response):
    captured = {}

    class Opener:
        def open(self, request, timeout):
            captured["request"] = request
            captured["timeout"] = timeout
            return response

    def fake_build_opener(*handlers):
        captured["handlers"] = handlers
        return Opener()

    monkeypatch.setattr(safe_http, "build_opener", fake_build_opener)
    return captured


def test_redirect_handler_refuses_every_hop():
    handler = NoRedirect()
    for target in (
        "http://api.exchange.coinbase.com/products",       # downgrade
        "https://127.0.0.1:2379/v2/keys",                  # loopback SSRF
        "https://169.254.169.254/latest/meta-data/",       # metadata SSRF
        "https://api.exchange.coinbase.com/other",         # even same-host
    ):
        assert handler.redirect_request(None, None, 302, "found", {}, target) is None


def test_opener_ignores_proxy_environment(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
    captured = _capture_opener(
        monkeypatch, _Response("https://api.exchange.coinbase.com/products"))
    request = Request("https://api.exchange.coinbase.com/products")
    response = open_https_get(request, timeout=3.0)
    assert response.status == 200
    proxy, redirect = captured["handlers"]
    assert isinstance(proxy, ProxyHandler) and proxy.proxies == {}
    assert isinstance(redirect, NoRedirect)
    assert captured["timeout"] == 3.0


@pytest.mark.parametrize("url", [
    "http://api.exchange.coinbase.com/products",
    "https://user:pass@api.exchange.coinbase.com/products",
    "https://api.exchange.coinbase.com/products#fragment",
    "https:///products",
    "ftp://api.exchange.coinbase.com/products",
])
def test_non_https_or_credentialed_origin_refused_before_socket(monkeypatch, url):
    def forbidden(*handlers):  # pragma: no cover - must never be reached
        raise AssertionError("opener built for a refused origin")

    monkeypatch.setattr(safe_http, "build_opener", forbidden)
    with pytest.raises(URLError):
        open_https_get(Request(url), timeout=1.0)


def test_non_get_and_body_refused_before_socket(monkeypatch):
    def forbidden(*handlers):  # pragma: no cover - must never be reached
        raise AssertionError("opener built for a refused request")

    monkeypatch.setattr(safe_http, "build_opener", forbidden)
    with pytest.raises(URLError):
        open_https_get(
            Request("https://api.exchange.coinbase.com/products",
                    data=b"{}", method="POST"),
            timeout=1.0,
        )


def test_response_from_another_origin_is_refused_and_closed(monkeypatch):
    response = _Response("https://169.254.169.254/latest/meta-data/")
    _capture_opener(monkeypatch, response)
    with pytest.raises(URLError):
        open_https_get(
            Request("https://api.exchange.coinbase.com/products"), timeout=1.0)
    assert response.closed


def test_redirect_status_response_is_refused_and_closed(monkeypatch):
    response = _Response("https://api.exchange.coinbase.com/products", status=302)
    _capture_opener(monkeypatch, response)
    with pytest.raises(URLError):
        open_https_get(
            Request("https://api.exchange.coinbase.com/products"), timeout=1.0)
    assert response.closed


def test_every_public_fetcher_uses_the_fail_closed_opener():
    from osiris_api import (
        celestial_watch,
        frontier_watch,
        global_market_watch,
        global_public_market_data,
        ocean_watch,
        public_market_data,
        world_event_watch,
    )

    for module in (
        celestial_watch,
        frontier_watch,
        global_market_watch,
        global_public_market_data,
        ocean_watch,
        public_market_data,
        world_event_watch,
    ):
        assert module.urlopen is open_https_get, module.__name__


def test_vendor_http_ignores_proxy_environment(monkeypatch):
    """Credential-bearing vendor requests must not honour env proxies."""
    import io
    import json

    from osiris_api.control_plane import vendors

    captured = {}

    class Opener:
        def open(self, request, timeout):
            return io.BytesIO(json.dumps({"ok": True}).encode())

    def fake_build_opener(*handlers):
        captured["handlers"] = handlers
        return Opener()

    monkeypatch.setenv("https_proxy", "http://127.0.0.1:8080")
    monkeypatch.setattr(vendors, "build_opener", fake_build_opener)
    assert vendors.HttpJson().request(
        "GET", "https://data.alpaca.markets/v2/stocks/bars") == {"ok": True}
    proxy, redirect = captured["handlers"]
    assert isinstance(proxy, ProxyHandler) and proxy.proxies == {}
    assert redirect.redirect_request(
        None, None, 302, "found", {}, "https://other.example") is None
