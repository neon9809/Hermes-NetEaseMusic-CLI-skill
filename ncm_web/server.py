"""HTTP server: the web UI + JSON API, delegating every call to the configured backend.

    python3 scripts/ncm-web.py                 # config from ~/.ncm-web/config.json
    python3 scripts/ncm-web.py --backend official --host 0.0.0.0 --port 8766

Endpoints (JSON unless noted) — identical for both backends:
  GET  /                       the UI (web/index.html)
  GET  /api/state              player state + play mode + speaker BLE hold state
  GET  /api/backend            {current, backends:[{id,name,summary,account}]}
  POST /api/backend            {"id": "official"|"community"}  — switch (stops playback first)
  GET  /api/account            logged-in account of the current backend
  POST /api/login/qr           {"url","img"?,"key"}  — start a QR login
  GET  /api/login/status?key=  {"status": waiting|scanned|ok|expired}
  POST /api/login/refresh | /api/logout
  GET  /api/search?q=&limit=   songs; each row carries `playable`
  POST /api/play               {"id","originalId"}  — plays, then verifies playback really started
  POST /api/play/query         {"q","artist"?}      — search → first playable → play
  POST /api/pause | /api/resume | /api/stop | /api/next | /api/prev
  POST /api/seek               {"seconds": 42}
  POST /api/volume             {"level": 0-100}
  POST /api/mode               {"mode": "list"|"one"|"shuffle"}
  GET  /api/queue              {"items":[...], "current", "total"}
  POST /api/queue              {"id"}  (+ {"next": true})   | /api/queue/clear | /api/queue/jump {"index"}
  GET  /api/liked?limit= | /api/daily?limit= | /api/fm?limit= | /api/history?limit=
  GET  /api/lyric?id=          time-synced lyric lines
  POST /api/like | /api/unlike {"id"}
  GET  /api/playlists/created | /api/playlists/collected
  GET  /api/playlist?id=&limit=   |  POST /api/playlist/play {"id"}
  POST /api/playlist {"name","privacy"?} | /api/playlist/add | /api/playlist/remove {"playlistId","ids":[...]}
  POST /api/cli                {"args":[...]}        — official: raw ncm-cli pass-through
  GET  /api/raw?path=          community: raw api-enhanced route, e.g. /song/url/v1?id=1

Security: 127.0.0.1 by default. `--host 0.0.0.0` exposes it to the LAN — it drives a logged-in
music account; set a token (NCM_WEB_TOKEN / config "token") unless every LAN device is trusted.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config as C
from . import mpv as M
from .official import CliError, OfficialBackend
from .community import CommunityBackend
from . import __version__

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
BACKENDS = {"official": OfficialBackend, "community": CommunityBackend}


# ───────────────────────── backend registry ─────────────────────────
class App:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._b: dict = {}
        self._lock = threading.Lock()
        self._acct: dict = {}   # backend id → (fetched_at, account) — ncm-cli logins cost ~1 s each

    def get(self, bid: str | None = None):
        bid = bid or self.cfg.get("backend") or "community"
        cls = BACKENDS.get(bid)
        if cls is None:
            raise CliError(f"未知后端 {bid!r}（可选：{' / '.join(BACKENDS)}）")
        with self._lock:
            if bid not in self._b:
                self._b[bid] = cls(self.cfg)
            return self._b[bid]

    def account(self, bid: str, ttl: float = 10.0) -> dict:
        hit = self._acct.get(bid)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            a = self.get(bid).account()
        except CliError as e:
            a = {"logged_in": False, "error": str(e)}
        except Exception as e:  # noqa: BLE001
            a = {"logged_in": False, "error": f"{type(e).__name__}: {e}"}
        self._acct[bid] = (time.time(), a)
        return a

    def invalidate(self, bid: str | None = None) -> None:
        if bid:
            self._acct.pop(bid, None)
        else:
            self._acct.clear()

    def switch(self, bid: str) -> dict:
        old = self.cfg.get("backend")
        try:
            self.get().stop()   # never two players at once
        except Exception:  # noqa: BLE001
            pass
        self.cfg = C.save({"backend": bid})
        self.invalidate()
        return {"current": bid, "previous": old, "backends": self.describe()}

    def describe(self) -> list:
        ids = list(BACKENDS)
        with ThreadPoolExecutor(max_workers=len(ids)) as ex:   # both accounts at once
            accounts = dict(zip(ids, ex.map(self.account, ids)))
        out = []
        for bid, cls in BACKENDS.items():
            out.append({"id": bid, "name": cls.name, "summary": cls.summary, "has_cli": cls.has_cli,
                        "current": bid == (self.cfg.get("backend") or "community"),
                        "account": accounts.get(bid)})
        return out


# ───────────────────────── small arg helpers ─────────────────────────
def need_int(q: dict, name: str, default, lo=1, hi=1000) -> int:
    try:
        v = int(q.get(name, default))
        assert lo <= v <= hi
    except (TypeError, ValueError, AssertionError):
        raise CliError(f"{name} 必须是 {lo}-{hi} 的整数") from None
    return v


def speaker(cfg: dict):
    try:
        with urllib.request.urlopen(cfg.get("speaker_state") or "", timeout=1.5) as r:
            d = json.loads(r.read().decode())
        return {"ble": d.get("ble_connected"), "hold": d.get("holds") or []}
    except (OSError, ValueError, urllib.error.URLError):
        return None


# ───────────────────────── handlers (b = backend, q = query, body = JSON body) ─────────────────────────
def h_state(b, q, body, app):
    st = b.state()
    st["backend"] = b.id
    st["speaker"] = speaker(app.cfg)
    return st


def h_search(b, q, body, app):
    kw = (q.get("q") or "").strip()
    if not kw:
        raise CliError("缺少 q")
    return b.search(kw, need_int(q, "limit", 20, 1, 100))


def h_play(b, q, body, app):
    sid = body.get("id") or body.get("encryptedId")
    if not sid:
        raise CliError("缺少 id")
    return b.play(sid, body.get("originalId"))


def h_play_query(b, q, body, app):
    kw = (body.get("q") or "").strip()
    if not kw:
        raise CliError("缺少 q")
    return b.play_query(kw, (body.get("artist") or "").strip())


def h_seek(b, q, body, app):
    try:
        sec = float(body.get("seconds"))
    except (TypeError, ValueError):
        raise CliError("seconds 必须是数字") from None
    return b.seek(sec)


def h_volume(b, q, body, app):
    try:
        lvl = int(body.get("level"))
        assert 0 <= lvl <= 100
    except (TypeError, ValueError, AssertionError):
        raise CliError("level 必须是 0-100") from None
    return b.volume(lvl)


def h_mode(b, q, body, app):
    mode = body.get("mode")
    if mode not in M.MODES:
        raise CliError("mode 必须是 list / one / shuffle")
    return b.set_mode(mode)


def h_queue(b, q, body, app):
    return b.queue()


def h_queue_add(b, q, body, app):
    sid = body.get("id") or body.get("encryptedId")
    if not sid:
        raise CliError("缺少 id")
    return b.queue_add(sid, body.get("originalId"), bool(body.get("next")))


def h_queue_jump(b, q, body, app):
    idx = body.get("index")
    if not isinstance(idx, int):
        raise CliError("index 必须是整数（0 起）")
    if not hasattr(b, "queue_jump"):
        raise CliError("当前后端不支持跳转队列")
    return b.queue_jump(idx)


def h_liked(b, q, body, app):
    return b.liked(need_int(q, "limit", 50, 1, 1000))


def h_daily(b, q, body, app):
    return b.daily(need_int(q, "limit", 30, 1, 100))


def h_fm(b, q, body, app):
    return b.fm(need_int(q, "limit", 6, 1, 30))


def h_lyric(b, q, body, app):
    sid = q.get("id")
    if not sid:
        raise CliError("缺少 id")
    return b.lyric(sid)


def _sid(body):
    sid = body.get("id") or body.get("encryptedId") or body.get("songId")
    if not sid:
        raise CliError("缺少 id")
    return sid


def h_like(b, q, body, app):
    return b.like(_sid(body))


def h_unlike(b, q, body, app):
    return b.unlike(_sid(body))


def h_playlists(b, q, body, app, kind):
    return b.playlists(kind)


def h_playlist(b, q, body, app):
    pid = q.get("id")
    if not pid:
        raise CliError("缺少 id")
    return b.playlist(pid, need_int(q, "limit", 100, 1, 1000))


def h_playlist_play(b, q, body, app):
    pid = body.get("id")
    if not pid:
        raise CliError("缺少 id")
    return b.playlist_play(pid)


def h_playlist_create(b, q, body, app):
    name = (body.get("name") or "").strip()
    if not name:
        raise CliError("缺少 name")
    return b.playlist_create(name, body.get("privacy"))


def _pid_ids(body):
    ids = body.get("ids") or []
    pid = body.get("playlistId") or body.get("id")
    if not pid or not ids:
        raise CliError("缺少 playlistId 或 ids")
    return pid, ids


def h_playlist_add(b, q, body, app):
    pid, ids = _pid_ids(body)
    return b.playlist_add(pid, ids)


def h_playlist_remove(b, q, body, app):
    pid, ids = _pid_ids(body)
    return b.playlist_remove(pid, ids)


def h_history(b, q, body, app):
    return b.history(need_int(q, "limit", 50, 1, 300))


def h_cli(b, q, body, app):
    args = body.get("args")
    if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
        raise CliError("args 必须是字符串数组")
    if not getattr(b, "has_cli", False):
        raise CliError("社区后端没有 ncm-cli；用 /api/raw?path=/song/detail?ids=… 调它的 API")
    return b.raw(args)


def h_raw(b, q, body, app):
    path = (q.get("path") or "").strip()
    if not path.startswith("/") or "cookie=" in path:
        raise CliError("path 必须以 / 开头，且不能带 cookie")
    if getattr(b, "has_cli", False):
        raise CliError("官方后端请用 /api/cli")
    return b.raw(path)


def h_backend(b, q, body, app):
    return {"current": app.cfg.get("backend") or "community", "backends": app.describe(),
            "quality": app.cfg.get("quality"), "qualities": C.QUALITIES, "version": __version__}


def h_backend_switch(b, q, body, app):
    return app.switch((body.get("id") or "").strip())


def h_backend_config(b, q, body, app):
    """Update a runtime setting: {"quality": "exhigh"} (community backend)."""
    patch = {}
    if "quality" in body:
        if body["quality"] not in C.QUALITIES:
            raise CliError("quality 必须是 " + " / ".join(C.QUALITIES))
        patch["quality"] = body["quality"]
    if not patch:
        raise CliError("没有可更新的设置")
    app.cfg = C.save(patch)
    b.cfg = app.cfg
    return {"ok": True, **patch}


def h_account(b, q, body, app):
    return b.account()


def h_login_qr(b, q, body, app):
    return b.login_qr()


def h_login_status(b, q, body, app):
    r = b.login_status(q.get("key"))
    if r.get("status") == "ok":
        app.invalidate(b.id)
    return r


def h_login_refresh(b, q, body, app):
    r = b.login_refresh()
    app.invalidate(b.id)
    return r


def h_logout(b, q, body, app):
    r = b.logout()
    app.invalidate(b.id)
    return r


ROUTES: dict = {
    ("GET", "/api/state"): h_state,
    ("GET", "/api/search"): h_search,
    ("POST", "/api/play"): h_play,
    ("POST", "/api/play/query"): h_play_query,
    ("POST", "/api/pause"): lambda b, q, body, app: b.pause(),
    ("POST", "/api/resume"): lambda b, q, body, app: b.resume(),
    ("POST", "/api/stop"): lambda b, q, body, app: b.stop(),
    ("POST", "/api/next"): lambda b, q, body, app: b.next(),
    ("POST", "/api/prev"): lambda b, q, body, app: b.prev(),
    ("POST", "/api/seek"): h_seek,
    ("POST", "/api/volume"): h_volume,
    ("POST", "/api/mode"): h_mode,
    ("GET", "/api/queue"): h_queue,
    ("POST", "/api/queue"): h_queue_add,
    ("POST", "/api/queue/clear"): lambda b, q, body, app: b.queue_clear(),
    ("POST", "/api/queue/jump"): h_queue_jump,
    ("GET", "/api/liked"): h_liked,
    ("GET", "/api/daily"): h_daily,
    ("GET", "/api/fm"): h_fm,
    ("GET", "/api/lyric"): h_lyric,
    ("POST", "/api/like"): h_like,
    ("POST", "/api/unlike"): h_unlike,
    ("GET", "/api/playlists/created"): lambda b, q, body, app: h_playlists(b, q, body, app, "created"),
    ("GET", "/api/playlists/collected"): lambda b, q, body, app: h_playlists(b, q, body, app, "collected"),
    ("GET", "/api/playlist"): h_playlist,
    ("POST", "/api/playlist/play"): h_playlist_play,
    ("POST", "/api/playlist"): h_playlist_create,
    ("POST", "/api/playlist/add"): h_playlist_add,
    ("POST", "/api/playlist/remove"): h_playlist_remove,
    ("GET", "/api/history"): h_history,
    ("POST", "/api/cli"): h_cli,
    ("GET", "/api/raw"): h_raw,
    ("GET", "/api/backend"): h_backend,
    ("POST", "/api/backend"): h_backend_switch,
    ("POST", "/api/backend/config"): h_backend_config,
    ("GET", "/api/account"): h_account,
    ("POST", "/api/login/qr"): h_login_qr,
    ("GET", "/api/login/status"): h_login_status,
    ("POST", "/api/login/refresh"): h_login_refresh,
    ("POST", "/api/logout"): h_logout,
}


# ───────────────────────── HTTP server ─────────────────────────
class Handler(BaseHTTPRequestHandler):
    server_version = f"ncm-web/{__version__}"
    app: App = None  # set in main()

    def log_message(self, fmt, *args):  # keep the console quiet; errors go to stderr
        if args and str(args[1]).startswith(("4", "5")):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _authed(self) -> bool:
        tok = self.app.cfg.get("token") or ""
        return not tok or self.headers.get("Authorization", "") == f"Bearer {tok}"

    def do_GET(self):  # noqa: N802
        if not self._authed():
            return self._json(401, {"error": "unauthorized"})
        path, _, qs = self.path.partition("?")
        if path in ("/", "/index.html"):
            return self._file("index.html")
        if path.startswith("/api/"):
            return self._api("GET", path, qs, b"")
        return self._file(path.lstrip("/"))

    def do_POST(self):  # noqa: N802
        if not self._authed():
            return self._json(401, {"error": "unauthorized"})
        path, _, qs = self.path.partition("?")
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        if path.startswith("/api/"):
            return self._api("POST", path, qs, body)
        self._json(404, {"error": "not found"})

    def _file(self, name: str) -> None:
        f = (WEB_DIR / name).resolve()
        if not str(f).startswith(str(WEB_DIR.resolve())) or not f.is_file():
            return self._json(404, {"error": "not found"})
        ctype = "text/html; charset=utf-8" if f.suffix == ".html" else (
            "text/css; charset=utf-8" if f.suffix == ".css" else (
                "text/javascript; charset=utf-8" if f.suffix == ".js" else "application/octet-stream"))
        self._send(200, f.read_bytes(), ctype)

    def _api(self, method: str, path: str, qs: str, body: bytes) -> None:
        h = ROUTES.get((method, path))
        if h is None:
            return self._json(404, {"error": f"no route {method} {path}"})
        try:
            q = {k: v[0] for k, v in urllib.parse.parse_qs(qs).items()}
            b = json.loads(body.decode("utf-8")) if body else {}
            if not isinstance(b, dict):
                raise CliError("请求体必须是 JSON 对象")
            backend = self.app.get()
            self._json(200, h(backend, q, b, self.app))
        except CliError as e:
            self._json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001 — surface the message, never crash the thread
            self._json(500, {"error": f"{type(e).__name__}: {e}"})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", help="bind address (default: config, else 127.0.0.1)")
    ap.add_argument("--port", type=int, help="port (default: config, else 8766)")
    ap.add_argument("--backend", choices=list(BACKENDS), help="override the configured backend for this run")
    ap.add_argument("--open", action="store_true", help="open the UI in the default browser")
    a = ap.parse_args(argv)

    cfg = C.load()
    if a.backend:
        cfg["backend"] = a.backend
    host = a.host or cfg.get("host") or "127.0.0.1"
    port = a.port or int(cfg.get("port") or 8766)
    if a.host or a.port:
        cfg["host"], cfg["port"] = host, port

    try:
        srv = ThreadingHTTPServer((host, port), Handler)
    except OSError as e:
        sys.exit(f"cannot bind {host}:{port} — {e}（已有实例在跑？）")
    srv.daemon_threads = True
    shown = "127.0.0.1" if host == "0.0.0.0" else host
    Handler.app = App(cfg)
    print(f"ncm-web {__version__} [{cfg.get('backend')}] → http://{shown}:{port}/   (Ctrl+C to stop)", flush=True)
    if a.open:
        threading.Timer(0.5, lambda: __import__("webbrowser").open(f"http://{shown}:{port}/")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
