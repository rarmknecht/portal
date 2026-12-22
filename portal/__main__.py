"""Portal agent entry point — starts media API + web UI servers."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import stat
import sys
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from portal import auth, config as cfg_mod, db, discovery, indexer, services, thumbnailer
from portal.allowlist import allowlist_roots
from portal.api import health, libraries, browse, metadata, thumbnail, stream, search
from portal.ui import routes as ui_routes
from portal.ui.security import LoopbackOnlyMiddleware
from portal.webclient import routes as webclient_routes
from portal.webclient.security import TailscaleIdentityMiddleware

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
log = logging.getLogger("portal")


def _require_loopback_bind(value: str) -> None:
    """Refuse to start the web UI on anything but a loopback address.

    ``LoopbackOnlyMiddleware`` (portal/ui/security.py) trusts the UI
    server's own peer address as its primary check — that only means
    anything if the server is actually bound to loopback. The UI has no
    authentication and exposes the API token via ``GET /api/config``, so a
    non-loopback ``web_ui_bind`` (e.g. from a hand-edited config or the
    settings page) would hand out unauthenticated access to any remote
    client. Bail out before any server starts rather than serve that.
    """
    if not cfg_mod.is_loopback_bind(value):
        log.error(
            "web_ui_bind=%r is not a loopback address — "
            "set web_ui_bind to 127.0.0.1 in ~/.portal/config.toml",
            value,
        )
        sys.exit(2)


def _ensure_api_token(cfg: cfg_mod.Config, path: Path) -> bool:
    """Generate and persist an api_token if the loaded config doesn't have one.

    The media API defaults to binding 0.0.0.0 (see AgentConfig.media_api_bind)
    because that's the point of the product — a phone on the LAN should be
    able to reach it. That's only safe because auth.verify_token now fails
    closed on an empty token, which in turn requires that a fresh install
    always ends up with a real token before any server starts serving.

    Mutates cfg.agent.api_token in place and writes the full config back to
    `path` via config.write_secure() (0600/0700, atomic) so the token
    survives restarts and is visible in the web UI. Returns True if a token
    was generated (and the file written), False if cfg already had one (in
    which case the file is left untouched).

    If cfg already had a token but it's shorter than a generated one
    (secrets.token_urlsafe(32) is 43 chars), logs a WARNING — never the
    token itself — since a LAN-facing API with no rate limiting is only as
    safe as the token is hard to guess. The config is not rewritten in
    that case; the fix is for the operator to clear it and restart.
    """
    if cfg.agent.api_token:
        if len(cfg.agent.api_token) < 32:
            log.warning(
                "api_token is only %d characters; a LAN-facing API with no "
                "rate limiting should use a long random token — clear "
                "api_token in %s and restart to generate one",
                len(cfg.agent.api_token),
                path,
            )
        return False
    cfg.agent.api_token = secrets.token_urlsafe(32)
    cfg_mod.write_secure(path, cfg_mod.dump(cfg))
    return True


def _tighten(path: Path, mode: int) -> None:
    """chmod *path* to *mode* if it exists, is ours, and isn't a symlink.
    Best effort — a read-only or foreign filesystem just logs."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid():
        return
    if st.st_mode & 0o777 != mode:
        try:
            os.chmod(path, mode)
        except OSError as exc:
            log.warning("Could not chmod %s to %o: %s", path, mode, exc)


def _build_media_app() -> FastAPI:
    from fastapi import Depends
    # No interactive docs on the LAN-facing port: /docs, /redoc and
    # /openapi.json are unauthenticated and describe every route.
    app = FastAPI(title="Portal Media API", version="1.0", docs_url=None, redoc_url=None, openapi_url=None)
    prefix = "/api/v1"
    guarded = {"dependencies": [Depends(auth.verify_token)]}
    app.include_router(health.router, prefix=prefix)  # health exempt — used for connectivity probing
    app.include_router(libraries.router, prefix=prefix, **guarded)
    app.include_router(browse.router, prefix=prefix, **guarded)
    app.include_router(metadata.router, prefix=prefix, **guarded)
    app.include_router(thumbnail.router, prefix=prefix, **guarded)
    app.include_router(stream.router, prefix=prefix, **guarded)
    app.include_router(search.router, prefix=prefix, **guarded)
    return app


def _build_ui_app() -> FastAPI:
    app = FastAPI(title="Portal Web UI", version="1.0", docs_url=None, redoc_url=None, openapi_url=None)
    # The UI has no auth of its own (see portal/ui/security.py) — it relies
    # entirely on being loopback-only. This middleware enforces that on
    # every request, since app.include_router() alone applies no such check.
    app.add_middleware(
        LoopbackOnlyMiddleware,
        get_port=lambda: services.config().agent.web_ui_port,
    )
    app.include_router(ui_routes.router)
    return app


def _build_web_client_app() -> FastAPI:
    """The browser client: its static files plus the read-only media API
    routes, guarded by Tailscale identity instead of the API token (see
    portal/webclient/security.py for why)."""
    app = FastAPI(title="Portal Web Client", version="1.0", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TailscaleIdentityMiddleware, get_config=lambda: services.config().web_client)
    prefix = "/api/v1"
    for module in (health, libraries, browse, metadata, thumbnail, stream):
        app.include_router(module.router, prefix=prefix)
    app.include_router(webclient_routes.router)
    return app


def _require_loopback_web_client(cfg: cfg_mod.Config) -> None:
    """Same reasoning as _require_loopback_bind(): the identity check means
    nothing unless tailscaled is the only thing that can connect."""
    wc = cfg.web_client
    if not wc.enabled:
        return
    if not cfg_mod.is_loopback_bind(wc.bind):
        log.error(
            "web_client.bind=%r is not a loopback address — the web client is "
            "reached through `tailscale serve`; set web_client.bind to 127.0.0.1",
            wc.bind,
        )
        sys.exit(2)
    if not any(u.strip() for u in wc.allowed_users):
        log.warning(
            "web_client is enabled but web_client.allowed_users is empty — every "
            "request will be refused. Add your Tailscale login (see `tailscale status`)."
        )


async def _run() -> None:
    cfg = cfg_mod.load()
    _require_loopback_bind(cfg.agent.web_ui_bind)
    _require_loopback_web_client(cfg)

    config_path = cfg_mod.DEFAULT_CONFIG_PATH
    if _ensure_api_token(cfg, config_path):
        log.info(
            "No api_token was configured; generated one and saved it to %s. "
            "View it in the web UI at http://127.0.0.1:%d/",
            config_path,
            cfg.agent.web_ui_port,
        )

    # Belt and braces: _ensure_api_token() above should make this
    # unreachable, but if cfg.agent.api_token is somehow still empty while
    # the media API is bound off-loopback, refuse to serve an unauthenticated
    # LAN-facing API rather than silently trust that invariant.
    if not cfg_mod.is_loopback_bind(cfg.agent.media_api_bind) and not cfg.agent.api_token:
        log.error(
            "media_api_bind=%r is not loopback and no api_token is set — "
            "refusing to serve the media API without authentication",
            cfg.agent.media_api_bind,
        )
        sys.exit(2)

    roots = allowlist_roots(cfg.libraries)

    if not roots and cfg.libraries:
        log.warning("No valid allowlist roots found — check your config paths")

    services.init(cfg, roots)

    # Everything this process creates from here on (index.db and its WAL,
    # thumbnails, temp files) is owner-only: the catalog and thumbnails of
    # someone's media are theirs, not every local account's.
    os.umask(0o077)

    cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for d in (cfg.thumbnails.cache_dir, cfg.logging.log_dir):
        d.mkdir(parents=True, exist_ok=True)
    thumbnailer.ensure_cache_dir(cfg.thumbnails.cache_dir)

    # Tighten what an older version may have created world-readable.
    for d in (cfg.data_dir, cfg.thumbnails.cache_dir, cfg.logging.log_dir):
        if d != Path.home():
            _tighten(d, 0o700)
    for suffix in ("", "-wal", "-shm"):
        _tighten(Path(str(cfg.db_path) + suffix), 0o600)

    await db.init(cfg.db_path)

    if roots:
        await indexer.start_watcher(roots, cfg.db_path)

    await discovery.advertise(cfg.agent.media_api_port)

    media_cfg = uvicorn.Config(
        _build_media_app(),
        host=cfg.agent.media_api_bind,
        port=cfg.agent.media_api_port,
        log_level="warning",
    )
    ui_cfg = uvicorn.Config(
        _build_ui_app(),
        host=cfg.agent.web_ui_bind,
        port=cfg.agent.web_ui_port,
        log_level="warning",
        # LoopbackOnlyMiddleware's peer check must see the real socket peer
        # (scope["client"]) — uvicorn's proxy_headers support (on by default)
        # would let a client-supplied X-Forwarded-For rewrite that address,
        # letting a remote caller impersonate a loopback peer.
        proxy_headers=False,
    )

    servers = [uvicorn.Server(media_cfg), uvicorn.Server(ui_cfg)]
    if cfg.web_client.enabled:
        servers.append(uvicorn.Server(uvicorn.Config(
            _build_web_client_app(),
            host=cfg.web_client.bind,
            port=cfg.web_client.port,
            log_level="warning",
            # Same as the UI: the loopback peer check must see the real
            # socket peer, not a client-supplied X-Forwarded-For.
            proxy_headers=False,
        )))

    log.info(
        "Portal agent started — media API on %s:%d, web UI on %s:%d",
        cfg.agent.media_api_bind,
        cfg.agent.media_api_port,
        cfg.agent.web_ui_bind,
        cfg.agent.web_ui_port,
    )

    if cfg.web_client.enabled:
        log.info(
            "Web client on %s:%d — expose it with: tailscale serve --bg %d",
            cfg.web_client.bind, cfg.web_client.port, cfg.web_client.port,
        )

    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        await discovery.deregister()


def main() -> None:
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        log.info("Portal agent stopped")
        sys.exit(0)


if __name__ == "__main__":
    main()
