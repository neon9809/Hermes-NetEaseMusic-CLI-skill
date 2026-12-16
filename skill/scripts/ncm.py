#!/usr/bin/env python3
"""ncm.py — one command per music request, on top of a running `ncm-web` service.

ncm-web is the single entry point for both backends (official ncm-cli / community api-enhanced),
so this script only speaks HTTP to it and never touches either API directly. That means the same
verbs work whichever backend the user picked in the web UI.

  ncm.py play "很难 张震岳"            # search, pick the first playable, play, verify
  ncm.py play "很难" --artist 张震岳    # force the artist
  ncm.py play "晴天" --dry-run         # show the pick without playing
  ncm.py search "廖俊涛" --limit 10    # hits with a 可播/不可播 column
  ncm.py liked --limit 50 --play       # play the most recent playable liked track
  ncm.py now                           # what is playing + speaker BLE hold state
  ncm.py pause | resume | stop | next | prev | mode shuffle | volume 60
  ncm.py queue [--add ID] [--clear]    # show / append / clear the queue
  ncm.py daily | fm | lyric | account | backend

Exit codes: 0 ok · 1 nothing playable · 2 the chosen song failed to start
            3 ncm-web / ncm-cli missing · 4 the service returned an error
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = os.environ.get("NCM_WEB_URL", "http://127.0.0.1:8766").rstrip("/")
TOKEN = os.environ.get("NCM_WEB_TOKEN", "")
HOME = Path(os.environ.get("NCM_WEB_HOME") or (Path.home() / ".ncm-web"))
CONFIG = HOME / "config.json"
SPEAKER = "http://127.0.0.1:8765/state"


# ───────────────────────── service plumbing ─────────────────────────
def _req(method: str, path: str, body=None, timeout: float = 120.0):
    data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
    hdr = {"Content-Type": "application/json"} if data else {}
    if TOKEN:
        hdr["Authorization"] = f"Bearer {TOKEN}"
    req = urllib.request.Request(BASE + path, data=data, headers=hdr, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def call(path: str, body=None, timeout: float = 120.0):
    """POST when a body is given, GET otherwise; exit 3/4 with a readable message on failure."""
    try:
        return _req("POST" if body is not None else "GET", path, body, timeout)
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error") or e.reason
        except Exception:  # noqa: BLE001
            msg = e.reason
        if e.code == 401:
            sys.exit(4, "ncm-web 需要 Bearer token：设置 NCM_WEB_TOKEN")
        sys.exit(4, f"ncm-web 返回 {e.code}：{msg}")
    except (urllib.error.URLError, OSError) as e:
        sys.exit(3, f"连不上 ncm-web（{BASE}）：{e}. 先启动服务，见 README「启动」一节。")


def ensure_service() -> None:
    """Start ncm-web from the command recorded in config.json when it is not answering."""
    try:
        _req("GET", "/api/state", timeout=3)
        return
    except Exception:  # noqa: BLE001
        pass
    cmd = []
    try:
        cmd = (json.loads(CONFIG.read_text("utf-8")).get("service") or {}).get("cmd") or []
    except (OSError, ValueError):
        pass
    if not cmd:
        sys.exit(3, f"ncm-web 没在跑（{BASE}），config.json 里也没有 service.cmd 可用于自启。")
    HOME.mkdir(parents=True, exist_ok=True)
    with open(HOME / "ncm-web.log", "a") as lf:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT,
                         start_new_session=True)
    for _ in range(60):
        time.sleep(0.25)
        try:
            _req("GET", "/api/state", timeout=2)
            return
        except Exception:  # noqa: BLE001
            continue
    sys.exit(3, "ncm-web 启动超时（看 ~/.ncm-web/ncm-web.log）")


# ───────────────────────── formatting ─────────────────────────
def dur(ms) -> str:
    m, sec = divmod(int(ms or 0) // 1000, 60)
    return f"{m}:{sec:02d}"


def line(i, s: dict) -> str:
    mark = "可播" if s.get("playable") else "不可播"
    return (f'{i:>3}. {mark:<4} {s.get("name", "")[:40]:<40} '
            f'{(s.get("artist") or "")[:26]:<26} {dur(s.get("duration")):>5}  {s.get("br") or "-"}')


def show(rows: list) -> None:
    for i, s in enumerate(rows, 1):
        print(line(i, s))


# ───────────────────────── commands ─────────────────────────
def cmd_play(a) -> int:
    ensure_service()
    d = call(f"/api/search?q={urllib.parse.quote(a.keyword)}&limit={a.limit}")
    rows = d.get("songs") or []
    if not a.quiet:
        show(rows)
    ok = [s for s in rows if s.get("playable")]
    if a.artist:
        narrowed = [s for s in ok if a.artist.lower() in (s.get("artist") or "").lower()]
        if narrowed:
            ok = narrowed
        elif ok:
            print(f"（没有可播的版本属于「{a.artist}」，退回全部可播结果）")
    if len(ok) <= a.index:
        print(f"✗ 「{a.keyword}」搜到的 {len(rows)} 首里没有第 {a.index + 1} 首可播版本")
        return 1
    s = ok[a.index]
    print(f'\n选中：{s["name"]} — {s.get("artist") or ""}  ({dur(s.get("duration"))}, {s.get("br") or "-"})')
    print(f'      {s.get("url") or ""}')
    if a.dry_run:
        return 0
    try:
        r = call("/api/play", {"id": s["id"], "originalId": s.get("originalId")}, timeout=180)
    except SystemExit:
        return 2
    st = r.get("state") or {}
    if st.get("status") in ("playing", "paused"):
        print(f'▶ {st.get("title")}   {st.get("progress")}')
        return 0
    print(f'✗ 「{s["name"]}」没能开始播放')
    return 2


def cmd_search(a) -> int:
    ensure_service()
    d = call(f"/api/search?q={urllib.parse.quote(a.keyword)}&limit={a.limit}")
    rows = [s for s in (d.get("songs") or []) if s.get("playable") or not a.playable_only]
    show(rows)
    print(f'\n可播 {d.get("playable", 0)} / 共 {len(d.get("songs") or [])}')
    return 0


def cmd_liked(a) -> int:
    ensure_service()
    d = call(f"/api/liked?limit={a.limit}")
    rows = d.get("songs") or []
    print(f'{d.get("playlist", {}).get("name", "红心歌单")} 最近 {len(rows)} 首：')
    show(rows)
    ok = [s for s in rows if s.get("playable")]
    print(f"\n可播 {len(ok)} / 不可播 {len(rows) - len(ok)}")
    if a.play and len(ok) > a.index:
        s = ok[a.index]
        print(f'\n选中：{s["name"]} — {s.get("artist") or ""}')
        r = call("/api/play", {"id": s["id"], "originalId": s.get("originalId")}, timeout=180)
        st = r.get("state") or {}
        print(f'▶ {st.get("title")}   {st.get("progress")}')
    return 0


def cmd_now(_a) -> int:
    ensure_service()
    st = call("/api/state")
    print(f'{st.get("status", "?"):<8} {st.get("title") or "（没在播）"}  {st.get("progress") or ""}'.rstrip())
    if st.get("error"):
        print(f'! {st["error"]}')
    print(f'后端 {st.get("backend")} · 模式 {st.get("mode")} · 队列 {st.get("queueLength")} 首 · 音量 {st.get("volume")}')
    sp = st.get("speaker")
    if isinstance(sp, dict):
        print(f'音箱 BLE {"已连" if sp.get("ble") else "断开"} · hold={",".join(sp.get("hold") or []) or "无"}')
    return 0


def cmd_simple(name: str):
    def fn(_a) -> int:
        ensure_service()
        r = call(f"/api/{name}", {})
        print(r.get("message") or r.get("label") or "ok")
        return 0
    return fn


def cmd_mode(a) -> int:
    ensure_service()
    if a.value:
        r = call("/api/mode", {"mode": a.value})
        print(r.get("label") or a.value)
    else:
        print(call("/api/state").get("mode"))
    return 0


def cmd_volume(a) -> int:
    ensure_service()
    if a.value is None:
        print(call("/api/state").get("volume"))
    else:
        print(call("/api/volume", {"level": a.value}).get("volume"))
    return 0


def cmd_queue(a) -> int:
    ensure_service()
    if a.clear:
        call("/api/queue/clear", {})
        print("队列已清空")
        return 0
    if a.add is not None:
        call("/api/queue", {"id": a.add, "next": a.next})
        print("已加入队列")
        return 0
    d = call("/api/queue")
    items = d.get("items") or []
    for q in items:
        print(f'{q.get("index", 0):>3}. {q.get("name") or q.get("title") or ""}  '
              f'{"  ← 在播" if q.get("current") else ""}')
    if not items:
        print("队列为空")
    return 0


def cmd_list(kind: str):
    def fn(a) -> int:
        ensure_service()
        path = "/api/daily" if kind == "daily" else "/api/fm"
        path += f"?limit={a.limit}"
        rows = call(path).get("songs") or []
        show(rows)
        if a.play and rows:
            s = next((r for r in rows if r.get("playable")), None)
            if s:
                r = call("/api/play", {"id": s["id"], "originalId": s.get("originalId")}, timeout=180)
                print(f'\n▶ {(r.get("state") or {}).get("title")}')
        return 0
    return fn


def cmd_lyric(a) -> int:
    ensure_service()
    sid = a.id
    if not sid:
        st = call("/api/state")
        sid = st.get("songId")
        if not sid:
            sys.exit(1, "没有在播放的歌，用 --id 指定歌曲 ID")
    d = call(f"/api/lyric?id={urllib.parse.quote(str(sid))}")
    lines = d.get("lines") or []
    if not lines:
        print("这首歌没有滚动歌词")
        return 0
    for ln in lines:
        print(f'{dur(ln["t"] * 1000):>5}  {ln["text"]}')
    return 0


def cmd_account(_a) -> int:
    ensure_service()
    d = call("/api/backend")
    for b in d.get("backends") or []:
        acc = b.get("account") or {}
        state = "当前" if b.get("current") else "    "
        who = (f'{acc.get("nickname")} (uid {acc.get("uid")})' if acc.get("logged_in")
               else f'未登录 {acc.get("message") or acc.get("error") or ""}'.strip())
        print(f'{state}  {b["id"]:<10} {b["name"]:<22} {who}')
    return 0


def cmd_backend(a) -> int:
    ensure_service()
    if a.id:
        d = call("/api/backend", {"id": a.id})
        print(f'已切换到 {d.get("current")}（之前的 {d.get("previous")} 已停止播放）')
        return 0
    d = call("/api/backend")
    print(f'当前后端：{d.get("current")}（音质 {d.get("quality")}）')
    for b in d.get("backends") or []:
        print(f'  {"*" if b.get("current") else " "} {b["id"]:<10} {b["name"]}')
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("play", help="search, pick a playable version, play it, verify it started")
    p.add_argument("keyword"); p.add_argument("--artist"); p.add_argument("--index", type=int, default=0)
    p.add_argument("--limit", type=int, default=10); p.add_argument("--dry-run", action="store_true")
    p.add_argument("-q", "--quiet", action="store_true", help="don't list the candidates")
    p.set_defaults(fn=cmd_play)

    p = sub.add_parser("search", help="search songs, mark the playable ones")
    p.add_argument("keyword"); p.add_argument("--limit", type=int, default=10)
    p.add_argument("--playable-only", action="store_true")
    p.set_defaults(fn=cmd_search)

    p = sub.add_parser("liked", help="which of the most recent liked tracks can play")
    p.add_argument("--limit", type=int, default=50); p.add_argument("--play", action="store_true")
    p.add_argument("--index", type=int, default=0, help="with --play: which playable one (0 = most recent)")
    p.set_defaults(fn=cmd_liked)

    sub.add_parser("now", help="current playback + backend + speaker state").set_defaults(fn=cmd_now)
    for name, hlp in (("pause", "pause"), ("resume", "resume"), ("stop", "stop and clear the queue"),
                      ("next", "next track"), ("prev", "previous track")):
        sub.add_parser(name, help=hlp).set_defaults(fn=cmd_simple(name))

    p = sub.add_parser("mode", help="play mode: list / one / shuffle")
    p.add_argument("value", nargs="?"); p.set_defaults(fn=cmd_mode)

    p = sub.add_parser("volume", help="get or set volume 0-100")
    p.add_argument("value", nargs="?", type=int); p.set_defaults(fn=cmd_volume)

    p = sub.add_parser("queue", help="show / append to / clear the play queue")
    p.add_argument("--add", help="song id to append"); p.add_argument("--next", action="store_true",
                                                                    help="with --add: insert next")
    p.add_argument("--clear", action="store_true"); p.set_defaults(fn=cmd_queue)

    p = sub.add_parser("daily", help="daily recommendations")
    p.add_argument("--limit", type=int, default=20); p.add_argument("--play", action="store_true")
    p.set_defaults(fn=cmd_list("daily"))

    p = sub.add_parser("fm", help="personal FM")
    p.add_argument("--limit", type=int, default=6); p.add_argument("--play", action="store_true")
    p.set_defaults(fn=cmd_list("fm"))

    p = sub.add_parser("lyric", help="time-synced lyric of the current song")
    p.add_argument("--id"); p.set_defaults(fn=cmd_lyric)

    sub.add_parser("account", help="login state of both backends").set_defaults(fn=cmd_account)

    p = sub.add_parser("backend", help="show or switch backend (official / community)")
    p.add_argument("id", nargs="?"); p.set_defaults(fn=cmd_backend)

    a = ap.parse_args()
    return a.fn(a) or 0


if __name__ == "__main__":
    sys.exit(main())
