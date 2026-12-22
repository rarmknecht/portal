"""The browser client: Tailscale-identity gate, read-only API, static files,
and the [web_client] config section surviving load/save round trips."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from portal import config as cfg_mod, db, services
from portal.__main__ import _build_ui_app, _build_web_client_app
from portal.ui import routes as ui_routes

USER = "you@github"
HOST = "box.tail1234.ts.net"


@pytest.fixture
def env(tmp_path: Path):
    root = tmp_path / "lib"
    (root / "sub").mkdir(parents=True)
    (root / "a.mp4").write_bytes(b"0123456789" * 100)
    (root / "notes.txt").write_text("not media")

    cfg = cfg_mod.Config()
    cfg.agent.api_token = "t" * 43
    cfg.data_dir = tmp_path / "data"
    cfg.thumbnails.cache_dir = tmp_path / "thumbs"
    cfg.thumbnails.cache_dir.mkdir()
    cfg.web_client.enabled = True
    cfg.web_client.allowed_users = [USER]
    asyncio.run(db.init(cfg.db_path))
    services.init(cfg, [root.resolve()])
    return cfg, root


def client(peer: str = "127.0.0.1") -> TestClient:
    return TestClient(_build_web_client_app(), client=(peer, 40000))


def ok_headers(**extra: str) -> dict[str, str]:
    return {"Host": HOST, "Tailscale-User-Login": USER, **extra}


def lib_token(c: TestClient) -> str:
    r = c.get("/api/v1/libraries", headers=ok_headers())
    assert r.status_code == 200, r.text
    return r.json()["libraries"][0]["path"]


# --- the gate ----------------------------------------------------------------

def test_allowed_user_through_tailscale_serve(env):
    c = client()
    tok = lib_token(c)
    names = {e["name"] for e in c.get("/api/v1/browse", params={"path": tok}, headers=ok_headers()).json()["entries"]}
    assert names == {"a.mp4", "notes.txt", "sub"}


def test_no_api_token_needed_or_used(env):
    # The point of the web client: browsers can't attach Authorization.
    c = client()
    assert c.get("/api/v1/libraries", headers=ok_headers()).status_code == 200


def test_rejects_non_loopback_peer(env):
    c = client("100.101.102.103")
    assert c.get("/api/v1/libraries", headers=ok_headers()).status_code == 403
    assert c.get("/", headers=ok_headers()).status_code == 403


def test_rejects_missing_identity(env):
    # Funnel traffic and tagged nodes arrive without the header.
    c = client()
    r = c.get("/api/v1/libraries", headers={"Host": HOST})
    assert r.status_code == 403
    assert "No Tailscale identity" in r.text


def test_rejects_user_not_in_allowlist(env):
    r = client().get("/", headers=ok_headers(**{"Tailscale-User-Login": "stranger@example.com"}))
    assert r.status_code == 403
    assert "stranger@example.com" in r.text


def test_login_match_is_case_insensitive(env):
    r = client().get("/", headers=ok_headers(**{"Tailscale-User-Login": USER.upper()}))
    assert r.status_code == 200


def test_empty_allowlist_refuses_everyone(env):
    env[0].web_client.allowed_users = []
    assert client().get("/", headers=ok_headers()).status_code == 403


@pytest.mark.parametrize("host", ["attacker.example:7844", "ts.net", "evilts.net", ""])
def test_rejects_foreign_host(env, host):
    # DNS rebinding: a page on attacker.example rebound to 127.0.0.1 is
    # same-origin with us and could set the identity header itself.
    r = client().get("/", headers=ok_headers(Host=host))
    assert r.status_code == 400


@pytest.mark.parametrize("host", ["127.0.0.1:7844", "localhost:7844", HOST, HOST + ":443"])
def test_accepts_loopback_and_tailnet_hosts(env, host):
    assert client().get("/", headers=ok_headers(Host=host)).status_code == 200


def test_allowed_hosts_extends_the_list(env):
    env[0].web_client.allowed_hosts = ["portal.home.arpa"]
    assert client().get("/", headers=ok_headers(Host="portal.home.arpa")).status_code == 200


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_read_only(env, method):
    r = client().request(method, "/api/v1/libraries", headers=ok_headers())
    assert r.status_code == 405


def test_security_headers_on_success_and_refusal(env):
    c = client()
    for r in (c.get("/", headers=ok_headers()), c.get("/", headers={"Host": HOST})):
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert "'unsafe-inline'" not in r.headers["content-security-policy"]
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["x-frame-options"] == "DENY"


# --- what it serves --------------------------------------------------------

def test_stream_range_for_safari(env):
    # Safari opens every video with a bytes=0-1 probe before it plays.
    c = client()
    tok = lib_token(c)
    entries = c.get("/api/v1/browse", params={"path": tok}, headers=ok_headers()).json()["entries"]
    video = next(e for e in entries if e["name"] == "a.mp4")
    r = c.get("/api/v1/stream", params={"path": video["path"]}, headers=ok_headers(Range="bytes=0-1"))
    assert r.status_code == 206
    assert r.content == b"01"
    assert r.headers["content-range"] == "bytes 0-1/1000"
    assert r.headers["content-type"] == "video/mp4"


def test_stream_still_refuses_non_media(env):
    c = client()
    tok = lib_token(c)
    entries = c.get("/api/v1/browse", params={"path": tok}, headers=ok_headers()).json()["entries"]
    notes = next(e for e in entries if e["name"] == "notes.txt")
    assert c.get("/api/v1/stream", params={"path": notes["path"]}, headers=ok_headers()).status_code == 415


def test_search_not_exposed(env):
    assert client().get("/api/v1/search", params={"q": "a"}, headers=ok_headers()).status_code == 404


@pytest.mark.parametrize("name", ["index.html", "app.js", "app.css", "manifest.webmanifest", "apple-touch-icon.png"])
def test_static_files(env, name):
    r = client().get("/" + name, headers=ok_headers())
    assert r.status_code == 200
    assert r.content


@pytest.mark.parametrize("name", ["security.py", "routes.py", "..%2fsecurity.py", "static"])
def test_only_named_static_files(env, name):
    assert client().get("/" + name, headers=ok_headers()).status_code == 404


# --- config ------------------------------------------------------------------

def test_config_round_trip(tmp_path):
    cfg = cfg_mod.Config()
    cfg.agent.api_token = "t" * 43
    cfg.web_client.enabled = True
    cfg.web_client.port = 7999
    cfg.web_client.allowed_users = [USER, 'quote"user@example.com']
    cfg.web_client.allowed_hosts = ["portal.home.arpa"]
    path = tmp_path / "config.toml"
    path.write_text(cfg_mod.dump(cfg))
    loaded = cfg_mod.load(path)
    assert loaded.web_client == cfg.web_client


def test_config_without_section_defaults_off(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[agent]\napi_token = "x"\n')
    wc = cfg_mod.load(path).web_client
    assert wc.enabled is False
    assert wc.bind == "127.0.0.1"
    assert wc.allowed_users == []


def _ui_post(body: dict):
    ui = TestClient(_build_ui_app(), client=("127.0.0.1", 40000))
    return ui.post(
        "/api/config",
        json=body,
        headers={"Host": "127.0.0.1:5567", "Origin": "http://127.0.0.1:5567"},
    )


def test_settings_save_keeps_web_client(env, tmp_path, monkeypatch):
    # The settings page doesn't know about [web_client]; saving from it
    # must not switch the web client off or drop the allowlist.
    path = tmp_path / "config.toml"
    path.write_text(cfg_mod.dump(env[0]))
    monkeypatch.setattr(ui_routes, "_CONFIG_PATH", path)
    body = cfg_mod.cfg_to_dict(env[0])
    del body["web_client"]
    assert _ui_post(body).status_code == 200
    assert cfg_mod.load(path).web_client.allowed_users == [USER]
    assert cfg_mod.load(path).web_client.enabled is True


def test_settings_save_rejects_non_loopback_web_client(env, tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(ui_routes, "_CONFIG_PATH", path)
    body = cfg_mod.cfg_to_dict(env[0])
    body["web_client"]["bind"] = "0.0.0.0"
    r = _ui_post(body)
    assert r.status_code == 400
    assert not path.exists()
