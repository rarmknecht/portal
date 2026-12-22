"""Tailscale-identity guard for the browser client.

The browser client exists for phones that can't run portal-app (iPhone).
A browser can't use the media API's credential: ``<video src>`` and
``<img src>`` send no ``Authorization`` header, and the token must never
ride in a URL (see portal/auth.py). So this listener uses a different
credential, the caller's tailnet identity, under these conditions:

  * It binds loopback only (enforced at startup), and every request's
    transport peer must be loopback. The only intended caller is
    tailscaled, running ``tailscale serve``, which terminates HTTPS with
    the tailnet's certificate and proxies here.
  * ``tailscale serve`` strips any client-supplied ``Tailscale-User-*``
    headers and sets ``Tailscale-User-Login`` to the identity WireGuard
    authenticated for the source node. It sends none for tagged nodes or
    for Funnel (public internet) traffic, so a request without the header
    is refused. Accidentally Funnel-ing this port exposes nothing.
  * The login must be in ``web_client.allowed_users``. An empty list
    refuses everyone: fail closed, the same stance auth.py takes on an
    empty api_token.
  * ``Host`` must be loopback, a ``*.ts.net`` MagicDNS name, or listed in
    ``web_client.allowed_hosts``. Without this, a web page that the desktop's
    own browser visits could DNS-rebind its hostname to 127.0.0.1 and,
    now same-origin, send the identity header itself.
  * Only GET and HEAD are served. The client is read-only, so there is
    nothing for a cross-site request to change.

Trust boundary: a local process on this machine can forge the identity
header, just as one can already read the API token from the loopback web
UI. This guard keeps remote parties out. It does not defend against code
already running as you.
"""

from __future__ import annotations

import logging
from typing import Callable

from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from portal.config import WebClientConfig
from portal.ui.security import _is_loopback_peer

log = logging.getLogger(__name__)

IDENTITY_HEADER = "tailscale-user-login"

_SAFE_METHODS = {"GET", "HEAD"}

# Every response: no framing, no referrer (path tokens are in URLs), no
# sniffing, and a CSP that allows only this origin. Entry names come from
# the filesystem, and the client renders them with textContent, never as
# HTML. The CSP is the backstop if that ever slips.
_SECURITY_HEADERS = [
    (b"content-security-policy",
     b"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
     b"media-src 'self'; connect-src 'self'; manifest-src 'self'; "
     b"base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-content-type-options", b"nosniff"),
    (b"cross-origin-resource-policy", b"same-origin"),
]


def _host_ok(host: str, port: int, extra: list[str]) -> bool:
    host = host.strip().lower()
    if not host:
        return False
    if host in {h.strip().lower() for h in extra}:
        return True
    if host in {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}:
        return True
    name = host.rsplit(":", 1)[0] if not host.startswith("[") else host
    return name.endswith(".ts.net") and name.count(".") >= 2


class TailscaleIdentityMiddleware:
    """Refuse every request that didn't come from an allowed tailnet user via
    ``tailscale serve``. ``get_config`` is read per request so tests (and a
    future live reload) see the current allowlist."""

    def __init__(self, app: ASGIApp, get_config: Callable[[], WebClientConfig]) -> None:
        self.app = app
        self._get_config = get_config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            # No websockets or lifespan surprises: there's nothing else here.
            if scope["type"] == "lifespan":
                await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        rejection = self._check(request, self._get_config())
        if rejection is not None:
            status_code, detail = rejection
            log.warning(
                "Web client refused %s %s (login=%r): %s",
                request.method, request.url.path,
                request.headers.get(IDENTITY_HEADER), detail,
            )
            headers = {k.decode(): v.decode() for k, v in _SECURITY_HEADERS}
            if status_code == 405:
                headers["allow"] = "GET, HEAD"
            response = PlainTextResponse(detail, status_code=status_code, headers=headers)
            await response(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                existing = {k.lower() for k, _ in message.get("headers", [])}
                message.setdefault("headers", [])
                message["headers"] = list(message["headers"]) + [
                    (k, v) for k, v in _SECURITY_HEADERS if k not in existing
                ]
            await send(message)

        await self.app(scope, receive, send_with_headers)

    @staticmethod
    def _check(request: Request, cfg: WebClientConfig) -> tuple[int, str] | None:
        if not _is_loopback_peer(request.scope):
            return 403, "The web client is reachable only through tailscale serve."

        if not _host_ok(request.headers.get("host") or "", cfg.port, cfg.allowed_hosts):
            return 400, "Invalid Host header"

        if request.method.upper() not in _SAFE_METHODS:
            return 405, "The web client is read-only."

        login = (request.headers.get(IDENTITY_HEADER) or "").strip()
        if not login:
            return 403, (
                "No Tailscale identity on this request. Open the web client "
                "through its https://<machine>.<tailnet>.ts.net address from a "
                "device signed in to your tailnet (tagged devices and Funnel "
                "traffic carry no identity and are refused)."
            )

        allowed = {u.strip().lower() for u in cfg.allowed_users if u.strip()}
        if login.lower() not in allowed:
            return 403, (
                f"Tailscale user {login!r} is not allowed. To allow it, add it to "
                "web_client.allowed_users in ~/.portal/config.toml and restart portal."
            )

        return None
