"""Fail-closed HTTPS opener for fixed-origin public/keyless feed fetches.

The vendor (``control_plane/vendors.HttpJson``), macro and peer-telemetry
paths already refuse redirects, but the public/keyless watch and market
fetchers used bare ``urllib.request.urlopen``. That silently follows
redirects -- including an https->http downgrade or a hop to a loopback /
link-local / metadata address -- and honours proxy environment variables.
Either reroute breaks the provenance the rest of the system relies on:
bytes fetched from a different origin would still be labelled (and
admitted) as the reviewed keyless source, and a compromised or spoofed
upstream could turn the fetcher into an SSRF probe of internal services.

``open_https_get`` is the single sanctioned opener for those fetchers:

- https only, with a hostname and no embedded credentials or fragment;
- GET only (these fetchers never send a body or credentials);
- redirects are refused, never followed (a 3xx surfaces as HTTPError,
  which callers already map to their fail-closed unavailable error);
- proxy environment variables are ignored (direct connection only);
- the final response URL must still be the exact origin requested.

Paper-only: this module fetches public data for local research; it
grants no licence, redistribution right, or live-trading authorization.
"""
from __future__ import annotations

import math
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

#: A fetch may never block unbounded: ``timeout=None`` would wait forever
#: on a hung upstream, and a non-finite or oversized timeout is a caller
#: bug, not a longer leash. Every sanctioned caller already uses 1..30s.
MAX_TIMEOUT_SECONDS = 30.0


class NoRedirect(HTTPRedirectHandler):
    """Refuse every redirect instead of following it to a new origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validated_origin(url: str) -> tuple[str, int | None]:
    if not isinstance(url, str):
        raise URLError("https_origin_required")
    parsed = urlsplit(url)
    try:
        port = parsed.port
    except ValueError:
        raise URLError("https_origin_required") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
        or port == 0
    ):
        raise URLError("https_origin_required")
    return parsed.hostname.lower(), port


def open_https_get(request: Request, timeout: float):
    """Open ``request`` direct, redirect-free; return the response.

    Signature matches the ``urlopen(request, timeout=...)`` call sites it
    replaces. Raises URLError before any socket is opened when the
    request is not a plain https GET to a credential-free origin, and
    after opening if the response somehow landed on another origin.
    """
    if not isinstance(request, Request) or request.get_method() != "GET":
        raise URLError("https_get_required")
    if request.data is not None:
        raise URLError("https_get_required")
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or not 0 < timeout <= MAX_TIMEOUT_SECONDS):
        raise URLError("https_timeout_unbounded")
    origin = _validated_origin(request.full_url)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    response = opener.open(request, timeout=timeout)
    try:
        status = getattr(response, "status", None)
        if isinstance(status, int) and 300 <= status < 400:
            raise URLError("https_redirect_refused")
        final_url = response.geturl() if hasattr(response, "geturl") else None
        # Exact URL, not just origin: bytes from a different path on the
        # same host are not the reviewed endpoint they would be
        # labelled as.
        if final_url is not None and (
                _validated_origin(final_url) != origin
                or final_url != request.full_url):
            raise URLError("https_redirect_refused")
    except BaseException:
        response.close()
        raise
    return response
