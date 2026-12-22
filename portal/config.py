"""Configuration loading — TOML file with hardcoded defaults."""

from __future__ import annotations

import ipaddress
import logging
import os
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

_DEFAULT_DATA_DIR = Path.home() / ".portal"
_DEFAULT_CONFIG_PATH = _DEFAULT_DATA_DIR / "config.toml"
# Public name for the above — __main__.py and portal/ui/routes.py both need
# the default config path and previously each had its own copy (__main__.py
# reached into the underscore-prefixed "private" name, routes.py hardcoded
# Path.home() / ".portal" / "config.toml" independently). One definition,
# two names: the underscore alias stays for existing internal call sites.
DEFAULT_CONFIG_PATH = _DEFAULT_CONFIG_PATH


@dataclass
class AgentConfig:
    # Intentionally LAN-facing by default — the whole point of the media API
    # is that a phone/TV on the LAN can reach it. This is safe only because
    # __main__._run() guarantees api_token is non-empty before serving (see
    # _ensure_api_token) and auth.verify_token now fails closed on an empty
    # token, so an unauthenticated client can't reach any guarded route.
    media_api_bind: str = "0.0.0.0"  # nosec B104
    media_api_port: int = 7842
    web_ui_bind: str = "127.0.0.1"
    web_ui_port: int = 5567
    api_token: str = ""


@dataclass
class WebClientConfig:
    """Browser client for phones that can't run portal-app (e.g. iPhone).

    Served on its own loopback-only listener and meant to be reached only
    through ``tailscale serve``, which terminates HTTPS with the tailnet's
    certificate and stamps every request with the caller's Tailscale
    identity. That identity, checked against ``allowed_users``, is the only
    credential: a browser's <video> element can't send an Authorization
    header, and the API token must never travel in a URL. See
    portal/webclient/security.py.
    """

    enabled: bool = False
    bind: str = "127.0.0.1"
    port: int = 7844
    # Tailscale login names (as shown by `tailscale status`, e.g.
    # "you@github"). Empty refuses everyone — fail closed.
    allowed_users: list[str] = field(default_factory=list)
    # Extra Host header values to accept besides loopback and *.ts.net.
    allowed_hosts: list[str] = field(default_factory=list)


@dataclass
class IndexingConfig:
    mode: str = "background"
    scan_on_startup: bool = True


@dataclass
class ThumbnailsConfig:
    cache_dir: Path = field(default_factory=lambda: _DEFAULT_DATA_DIR / "thumbnails")
    max_cache_size_mb: int = 500
    prefer_embedded: bool = True


@dataclass
class LoggingConfig:
    log_dir: Path = field(default_factory=lambda: _DEFAULT_DATA_DIR / "logs")
    max_size_mb: int = 150
    rotation: str = "size"


@dataclass
class Config:
    agent: AgentConfig = field(default_factory=AgentConfig)
    libraries: list[str] = field(default_factory=list)
    web_client: WebClientConfig = field(default_factory=WebClientConfig)
    indexing: IndexingConfig = field(default_factory=IndexingConfig)
    thumbnails: ThumbnailsConfig = field(default_factory=ThumbnailsConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    data_dir: Path = _DEFAULT_DATA_DIR

    @property
    def db_path(self) -> Path:
        return self.data_dir / "index.db"


def write_secure(path: Path, content: str) -> None:
    """Write `content` to `path` so only the owner can read it.

    The parent directory is created (or tightened) to 0700 and the file
    itself is written with 0600 permissions via a temp-file-then-rename
    so a reader never observes a partially written file, and a crash
    mid-write leaves the previous contents (if any) untouched.
    """
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        if parent.stat().st_uid == os.getuid():
            os.chmod(parent, 0o700)
    except OSError:
        pass

    fd, tmp_name = tempfile.mkstemp(dir=parent, prefix=".config-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def secure_existing(path: Path) -> None:
    """Tighten permissions on an already-existing config file in place.

    Safe to call even when the file doesn't exist yet. Only acts on
    files/directories owned by the current user, and never raises —
    callers should still guard with try/except for anything unexpected
    from the filesystem (e.g. a read-only mount).

    Uses os.lstat (never follows symlinks) and does nothing — just a DEBUG
    log — if the config file or its parent directory is itself a symlink,
    so a planted link (e.g. ~/.portal/config.toml -> /etc/shadow, or
    ~/.portal itself replaced with a symlink) can never redirect a chmod
    onto an attacker-chosen target. Separately, the parent directory is
    never chmod'd if it is exactly Path.home() — a misconfigured data_dir
    pointing straight at $HOME must not have its permissions rewritten.
    """
    changed = False
    parent = path.parent

    try:
        parent_lst = os.lstat(parent)
    except OSError:
        parent_lst = None

    try:
        path_lst = os.lstat(path)
    except OSError:
        path_lst = None

    parent_is_symlink = parent_lst is not None and stat.S_ISLNK(parent_lst.st_mode)
    path_is_symlink = path_lst is not None and stat.S_ISLNK(path_lst.st_mode)

    if parent_is_symlink or path_is_symlink:
        logger.debug(
            "Skipping permission tightening for %s: %s is a symlink",
            path,
            parent if parent_is_symlink else path,
        )
        return

    if parent_lst is not None and parent_lst.st_uid == os.getuid():
        if parent == Path.home():
            logger.debug(
                "Skipping chmod of %s: it is the home directory", parent
            )
        else:
            mode = parent_lst.st_mode & 0o777
            if mode != 0o700:
                os.chmod(parent, 0o700)
                changed = True

    if path_lst is not None and path_lst.st_uid == os.getuid():
        mode = path_lst.st_mode & 0o777
        if mode != 0o600:
            os.chmod(path, 0o600)
            changed = True

    if changed:
        logger.info("Tightened permissions on %s to owner-only (0600/0700)", path)


def is_loopback_bind(value: str) -> bool:
    """Whether `value` is a bind address that only accepts local connections.

    True for the literal string "localhost" or any address for which
    ``ipaddress.ip_address(value).is_loopback`` is true (127.0.0.0/8, ::1).
    Never raises: an unparsable value — "", "garbage", "127.0.0.1:5567"
    (a host:port pair, not a bare address), a hostname, "0.0.0.0", or any
    other non-loopback address — simply returns False.

    Shared by __main__._require_loopback_bind() (refuses to start the web
    UI server on a non-loopback bind) and the POST /api/config validation
    in portal/ui/routes.py (refuses to save one), so the two can't drift.
    """
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def load(path: Path = _DEFAULT_CONFIG_PATH) -> Config:
    try:
        secure_existing(path)
    except OSError as exc:
        logger.warning("Could not tighten permissions on %s: %s", path, exc)

    cfg = Config()
    if not path.exists():
        return cfg

    with open(path, "rb") as f:
        raw = tomllib.load(f)

    if agent := raw.get("agent"):
        cfg.agent = AgentConfig(
            media_api_bind=agent.get("media_api_bind", cfg.agent.media_api_bind),
            media_api_port=agent.get("media_api_port", cfg.agent.media_api_port),
            web_ui_bind=agent.get("web_ui_bind", cfg.agent.web_ui_bind),
            web_ui_port=agent.get("web_ui_port", cfg.agent.web_ui_port),
            api_token=agent.get("api_token", cfg.agent.api_token),
        )

    if libs := raw.get("libraries"):
        cfg.libraries = libs.get("allowlist", cfg.libraries)

    if wc := raw.get("web_client"):
        cfg.web_client = WebClientConfig(
            enabled=bool(wc.get("enabled", cfg.web_client.enabled)),
            bind=wc.get("bind", cfg.web_client.bind),
            port=wc.get("port", cfg.web_client.port),
            allowed_users=[str(u) for u in wc.get("allowed_users", cfg.web_client.allowed_users)],
            allowed_hosts=[str(h) for h in wc.get("allowed_hosts", cfg.web_client.allowed_hosts)],
        )

    if idx := raw.get("indexing"):
        cfg.indexing = IndexingConfig(
            mode=idx.get("mode", cfg.indexing.mode),
            scan_on_startup=idx.get("scan_on_startup", cfg.indexing.scan_on_startup),
        )

    if thumbs := raw.get("thumbnails"):
        cache_dir = thumbs.get("cache_dir")
        cfg.thumbnails = ThumbnailsConfig(
            cache_dir=Path(cache_dir).expanduser() if cache_dir else cfg.thumbnails.cache_dir,
            max_cache_size_mb=thumbs.get("max_cache_size_mb", cfg.thumbnails.max_cache_size_mb),
            prefer_embedded=thumbs.get("prefer_embedded", cfg.thumbnails.prefer_embedded),
        )

    if log := raw.get("logging"):
        log_dir = log.get("log_dir")
        cfg.logging = LoggingConfig(
            log_dir=Path(log_dir).expanduser() if log_dir else cfg.logging.log_dir,
            max_size_mb=log.get("max_size_mb", cfg.logging.max_size_mb),
            rotation=log.get("rotation", cfg.logging.rotation),
        )

    return cfg


def _maybe_tilde(p: Path) -> str:
    try:
        return "~/" + str(p.relative_to(Path.home()))
    except ValueError:
        return str(p)


def cfg_to_dict(cfg: Config) -> dict:
    """Serialise a Config to the plain-dict shape used by dump()/the UI.

    Takes a Config argument rather than reaching into portal.services, so
    this module never imports services/routes (that would be a cycle —
    services imports config, and routes imports both).
    """
    return {
        "agent": {
            "media_api_bind": cfg.agent.media_api_bind,
            "media_api_port": cfg.agent.media_api_port,
            "web_ui_bind": cfg.agent.web_ui_bind,
            "web_ui_port": cfg.agent.web_ui_port,
            "api_token": cfg.agent.api_token,
        },
        "libraries": cfg.libraries,
        "web_client": {
            "enabled": cfg.web_client.enabled,
            "bind": cfg.web_client.bind,
            "port": cfg.web_client.port,
            "allowed_users": cfg.web_client.allowed_users,
            "allowed_hosts": cfg.web_client.allowed_hosts,
        },
        "indexing": {
            "mode": cfg.indexing.mode,
            "scan_on_startup": cfg.indexing.scan_on_startup,
        },
        "thumbnails": {
            "cache_dir": _maybe_tilde(cfg.thumbnails.cache_dir),
            "max_cache_size_mb": cfg.thumbnails.max_cache_size_mb,
            "prefer_embedded": cfg.thumbnails.prefer_embedded,
        },
        "logging": {
            "log_dir": _maybe_tilde(cfg.logging.log_dir),
            "max_size_mb": cfg.logging.max_size_mb,
            "rotation": cfg.logging.rotation,
        },
    }


def _toml_str(v: str) -> str:
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _dict_to_toml(data: dict) -> str:
    lines: list[str] = []

    agent = data.get("agent", {})
    lines += [
        "[agent]",
        # Same LAN-facing-by-default rationale as AgentConfig.media_api_bind
        # above — this is only the fallback used when a caller's dict omits
        # the key entirely; a loaded/edited config always carries an
        # explicit value.
        f'media_api_bind = {_toml_str(str(agent.get("media_api_bind", "0.0.0.0")))}',  # nosec B104
        f'media_api_port = {int(agent.get("media_api_port", 7842))}',
        f'web_ui_bind = {_toml_str(str(agent.get("web_ui_bind", "127.0.0.1")))}',
        f'web_ui_port = {int(agent.get("web_ui_port", 5567))}',
    ]
    tok = str(agent.get("api_token", "")).strip()
    if tok:
        lines.append(f"api_token = {_toml_str(tok)}")
    lines.append("")

    libs = [p for p in data.get("libraries", []) if str(p).strip()]
    items = ", ".join(_toml_str(str(p)) for p in libs)
    lines += ["[libraries]", f"allowlist = [{items}]", ""]

    wc = data.get("web_client") or {}
    users = ", ".join(_toml_str(str(u)) for u in wc.get("allowed_users", []) if str(u).strip())
    hosts = ", ".join(_toml_str(str(h)) for h in wc.get("allowed_hosts", []) if str(h).strip())
    lines += [
        "[web_client]",
        f'enabled = {"true" if wc.get("enabled", False) else "false"}',
        f'bind = {_toml_str(str(wc.get("bind", "127.0.0.1")))}',
        f'port = {int(wc.get("port", 7844))}',
        f"allowed_users = [{users}]",
        f"allowed_hosts = [{hosts}]",
        "",
    ]

    idx = data.get("indexing", {})
    lines += [
        "[indexing]",
        f'mode = {_toml_str(str(idx.get("mode", "background")))}',
        f'scan_on_startup = {"true" if idx.get("scan_on_startup", True) else "false"}',
        "",
    ]

    th = data.get("thumbnails", {})
    lines += [
        "[thumbnails]",
        f'cache_dir = {_toml_str(str(th.get("cache_dir", "~/.portal/thumbnails")))}',
        f'max_cache_size_mb = {int(th.get("max_cache_size_mb", 500))}',
        f'prefer_embedded = {"true" if th.get("prefer_embedded", True) else "false"}',
        "",
    ]

    lg = data.get("logging", {})
    lines += [
        "[logging]",
        f'log_dir = {_toml_str(str(lg.get("log_dir", "~/.portal/logs")))}',
        f'max_size_mb = {int(lg.get("max_size_mb", 150))}',
        f'rotation = {_toml_str(str(lg.get("rotation", "size")))}',
        "",
    ]

    return "\n".join(lines)


def dump(cfg: Config) -> str:
    """Serialise a full Config back to TOML text (for write_secure())."""
    return _dict_to_toml(cfg_to_dict(cfg))
