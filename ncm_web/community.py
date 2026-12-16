"""Community backend: NeteaseCloudMusicApiEnhanced/api-enhanced + an mpv instance we own.

api-enhanced speaks the *app* protocol (eapi/weapi with a MUSIC_U cookie), so the grant check
matches what the phone client allows: VIP-only and single-purchase tracks resolve to a full
stream for a paying account. In exchange it is an unofficial, reverse-engineered API that NetEase
can change or rate-limit at any time — see README "Choosing a backend".

Layout of this file:
  api()            HTTP to the local api-enhanced server (cookie in a header, never in the URL)
  queue + mpv      play queue lives here (not in mpv) so expired stream URLs are re-fetched lazily
  library          search / liked / playlists / daily / FM / history → the same row shape as official
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import config as C
from . import mpv as M
from .official import CliError

API_REPO = "https://github.com/NeteaseCloudMusicApiEnhanced/api-enhanced"
API_TTL_CODES = (200, 801, 802, 803)   # 801 waiting / 802 scanned / 803 authorised (QR login)
LRC_TAG = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def parse_lrc(text: str) -> list:
    """Time-synced lines from LRC text; one line may carry several timestamps."""
    out = []
    for ln in (text or "").splitlines():
        tags = list(LRC_TAG.finditer(ln))
        if not tags:
            continue
        body = ln[tags[-1].end():].strip()
        if not body:
            continue
        for m in tags:
            ms = int((m.group(3) or "0").ljust(3, "0"))
            out.append({"t": int(m.group(1)) * 60 + int(m.group(2)) + ms / 1000, "text": body})
    out.sort(key=lambda x: x["t"])
    return out


class CommunityBackend:
    id = "community"
    name = "社区 API（api-enhanced）"
    summary = "开源逆向的网易云 App 协议 API（NeteaseCloudMusicApiEnhanced/api-enhanced）+ 本地 mpv。曲库和手机端一致：VIP、单曲付费曲目都能拿完整音源。代价是非官方接口，网易随时可能改动或风控。"
    has_cli = False

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.q: list = []          # rows (same shape as official)
        self.pos = -1
        self.mode = "list"
        self._api_up = False
        self._api_lock = threading.Lock()
        self._uid = None
        self._loading = False      # loadfile sent, file-loaded not yet seen
        self._loaded = threading.Event()
        self._load_err = None
        self._play_err = None      # why playback stopped on its own (device gone / stream died)
        self.player = M.Player(C.MPV_SOCK, C.HOME / "mpv.log", cfg.get("mpv_bin") or "")
        self.player.on_event = self._on_event
        self._restore()

    # ───────────────────────── cookie ─────────────────────────
    def cookie(self) -> str:
        try:
            return C.COOKIE_FILE.read_text("utf-8").strip()
        except OSError:
            return ""

    @staticmethod
    def _save_cookie(cookie: str) -> None:
        C.HOME.mkdir(parents=True, exist_ok=True)
        C.COOKIE_FILE.write_text(cookie.strip(), "utf-8")
        os.chmod(C.COOKIE_FILE, 0o600)

    # ───────────────────────── api-enhanced server ─────────────────────────
    def _ping(self) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.cfg['api_port']}/inner/version", timeout=1.5) as r:
                return r.status == 200
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def ensure_api(self) -> None:
        """Start the local api-enhanced server (127.0.0.1 only — it carries the account cookie) if it is down."""
        if self._api_up:
            return
        with self._api_lock:
            if self._api_up:
                return
            if self._ping():
                self._api_up = True
                return
            api_dir = Path(self.cfg.get("api_dir") or C.API_DIR)
            if not (api_dir / "app.js").exists():
                raise CliError(f"社区 API 未安装：运行 install.sh，或 git clone {API_REPO} {api_dir}")
            if not (api_dir / "node_modules").exists():
                raise CliError(f"社区 API 依赖未安装：cd {api_dir} && pnpm install --prod")
            node = self.cfg.get("node_bin") or shutil.which("node")
            if not node:
                raise CliError("未找到 node（社区后端需要 Node ≥ 22）：brew install node")
            C.HOME.mkdir(parents=True, exist_ok=True)
            with open(C.HOME / "api.log", "a") as lf:
                subprocess.Popen([node, "app.js"], cwd=str(api_dir), stdin=subprocess.DEVNULL, stdout=lf,
                                 stderr=subprocess.STDOUT, start_new_session=True,
                                 env={**os.environ, "PORT": str(self.cfg["api_port"]), "HOST": "127.0.0.1"})
            for _ in range(100):
                time.sleep(0.2)
                if self._ping():
                    self._api_up = True
                    return
            raise CliError(f"社区 API 启动超时（看 {C.HOME / 'api.log'}）")

    def api(self, path: str, **params) -> dict:
        """GET a route on the local API server. Login goes in the Cookie header, not the URL.

        A nonce defeats the server's 2-minute response cache, whose key is the URL alone — so
        an anonymous and a logged-in call would otherwise collide.
        """
        self.ensure_api()
        params["_t"] = str(time.time_ns())
        params.pop("cookie", None)
        url = f"http://127.0.0.1:{self.cfg['api_port']}{path}?{urllib.parse.urlencode(params, doseq=True)}"
        hdr = {"Cookie": ck} if (ck := self.cookie()) else {}
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=30) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:
            self._api_up = False if e.code in (502, 503) else self._api_up
            raise CliError(f"API {path} → HTTP {e.code} {e.read()[:160].decode('utf-8', 'replace')}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            self._api_up = False
            raise CliError(f"社区 API 不可达（{e}）") from None
        code = d.get("code")
        if code == 301:
            raise CliError("社区后端未登录：在「后端与账号」页扫码登录")
        if code not in API_TTL_CODES and code is not None:
            raise CliError(f"API {path} → code={code} {d.get('message') or d.get('msg') or ''}".strip())
        return d

    # ───────────────────────── rows ─────────────────────────
    @staticmethod
    def _artists(s: dict) -> str:
        return ", ".join(str(a.get("name") or "") for a in (s.get("ar") or s.get("artists") or []) if isinstance(a, dict))

    @staticmethod
    def _album(s: dict) -> dict:
        return s.get("al") or s.get("album") or {}

    @staticmethod
    def row(s: dict, p: dict | None = None, liked: bool | None = None) -> dict:
        """`p` is the song's privilege object; `plLevel == none` means the API serves no stream."""
        pl = (p or {}).get("plLevel")
        sid = s.get("id")
        return {
            "id": sid, "originalId": sid, "name": s.get("name"),
            "artist": CommunityBackend._artists(s), "album": CommunityBackend._album(s).get("name"),
            "duration": s.get("dt") or s.get("duration") or 0,
            "playable": True if p is None else pl not in (None, "", "none"),
            "br": pl, "fee": (p or {}).get("fee"), "liked": liked,
            "cover": CommunityBackend._album(s).get("picUrl"),
            "url": f"https://music.163.com/#/song?id={sid}",
        }

    @staticmethod
    def prow(p: dict) -> dict:
        pid = p.get("id")
        return {"id": pid, "originalId": pid, "name": p.get("name"), "trackCount": p.get("trackCount"),
                "playCount": p.get("playCount"), "cover": p.get("coverImgUrl") or p.get("coverImgId_str"),
                "creator": (p.get("creator") or {}).get("nickname"), "specialType": p.get("specialType"),
                "url": f"https://music.163.com/#/playlist?id={pid}"}

    def detail(self, ids: list) -> tuple:
        """Songs + privileges in one /song/detail call (privileges align by index)."""
        ids = [str(i) for i in ids if i]
        d = self.api("/song/detail", ids=",".join(ids))
        return d.get("songs") or [], d.get("privileges") or []

    def _rows(self, songs: list, privs: list | None = None, liked=None) -> list:
        if privs is None and songs:
            _, privs = self.detail([s.get("id") for s in songs])
        by_id = {p.get("id"): p for p in (privs or [])}
        return [self.row(s, by_id.get(s.get("id")), liked) for s in songs]

    # ───────────────────────── stream + mpv ─────────────────────────
    def _stream(self, sid) -> dict:
        d = self.api("/song/url/v1", id=sid, level=self.cfg.get("quality") or "exhigh").get("data") or []
        x = d[0] if d else {}
        if not x.get("url"):
            raise CliError("这首歌暂无音源（需要登录、会员，或已下架）")
        return x

    def _start(self) -> None:
        """Resolve a fresh URL for q[pos] (they expire in ~20 min) and hand it to mpv."""
        s = self.q[self.pos]
        info = self._stream(s["id"])
        self.player.ensure()
        self._apply_mode()
        with self.lock:
            self._loading = True
            self._load_err = None
            self._play_err = None
            self._loaded.clear()
            s["trial"] = bool(info.get("freeTrialInfo"))
        ok, _ = self.player.cmd(["loadfile", info["url"], "replace"])
        if not ok:
            with self.lock:
                self._loading = False
            raise CliError("mpv 不接受 loadfile（看 " + str(C.HOME / "mpv.log") + "）")
        # mpv keeps `pause` across files; an explicit play/next must actually play.
        self.player.set("pause", False)
        self._save()

    def _wait_loaded(self, timeout: float = 12.0) -> dict:
        self._loaded.wait(timeout)
        err = self._load_err
        if err:
            raise CliError(f"「{self.q[self.pos]['name'] if 0 <= self.pos < len(self.q) else '这首歌'}」音源加载失败：{err}")
        if not self._loaded.is_set():
            raise CliError("音源加载超时")
        return self.state()

    def _on_event(self, ev: dict) -> None:
        e = ev.get("event")
        if e == "file-loaded":
            with self.lock:
                self._loading = False
            self._loaded.set()
        elif e == "end-file":
            reason = ev.get("reason")
            with self.lock:
                was_loading = self._loading
                self._loading = False
            if reason == "eof":
                self._advance(1)
            elif reason in ("error", "unknown"):
                if was_loading:
                    self._load_err = ev.get("file_error") or reason
                    self._loaded.set()
                elif self._output_device_gone():
                    # Not a bad stream: the audio output device vanished (a Bluetooth speaker that
                    # disconnected or rebooted). Never auto-advance here — that is how music came
                    # back on by itself after a speaker reboot. Stop and tell the user.
                    self._fail_play("音频输出设备不可用（音箱断开或重启）——已停止，不会自动重播")
                elif len(self.q) > 1:
                    self._advance(1)   # stream died mid-play → skip to the next track
                else:
                    self._fail_play(f"播放中断：{ev.get('file_error') or reason}——已停止，不会自动重播")

    def _output_device_gone(self) -> bool:
        """True when mpv's configured output device is no longer offered (CoreAudio drops a
        Bluetooth sink when the speaker goes away). Read-only mpv queries, no side effects."""
        want = self.player.prop("audio-device")
        if not want or want == "auto":
            return False
        lst = self.player.prop("audio-device-list")
        if not isinstance(lst, list) or not lst:
            return False
        return not any(isinstance(d, dict) and d.get("name") == want for d in lst)

    def _fail_play(self, message: str) -> None:
        """Leave the queue/position intact, remember `message` for state(), stop here."""
        with self.lock:
            self._play_err = message
            self._loading = False
        print(f"[play-error] {message}", flush=True)

    def _advance(self, step: int) -> None:
        with self.lock:
            n = len(self.q)
            if not n:
                return
            tries = 0
            while tries < n:
                tries += 1
                if self.mode == "shuffle" and n > 1 and step > 0:
                    new = self.pos
                    while new == self.pos:
                        new = random.randrange(n)
                else:
                    new = (self.pos + step) % n
                self.pos = new
                try:
                    self._start()
                    return
                except CliError as e:
                    if os.environ.get("NCM_WEB_DEBUG"):
                        print(f"[skip] {self.q[self.pos].get('name')}: {e}", flush=True)

    def _apply_mode(self) -> None:
        if self.player.alive():
            lf, _, _ = M.MODES[self.mode]
            self.player.set("loop-file", "yes" if lf else "no")
            self.player.set("loop-playlist", "no")   # the queue lives here, not in mpv
            self.player.set("shuffle", "no")

    def _save(self) -> None:
        try:
            C.HOME.mkdir(parents=True, exist_ok=True)
            C.QUEUE_FILE.write_text(json.dumps({"items": self.q, "pos": self.pos, "mode": self.mode}, ensure_ascii=False), "utf-8")
        except OSError:
            pass

    def _restore(self) -> None:
        try:
            d = json.loads(C.QUEUE_FILE.read_text("utf-8"))
            self.q, self.pos, self.mode = d.get("items") or [], int(d.get("pos", -1)), d.get("mode") if d.get("mode") in M.MODES else "list"
        except (OSError, ValueError):
            pass

    # ───────────────────────── playback ─────────────────────────
    def state(self) -> dict:
        with self.lock:
            q, pos, mode = list(self.q), self.pos, self.mode
            loading = self._loading
            play_err = self._play_err
        st = {"status": "stopped", "title": None, "position": 0, "duration": 0, "progress": f"{M.hms(0)} / {M.hms(0)}",
              "volume": None, "currentIndex": pos, "queueLength": len(q), "mode": mode, "backend": self.id,
              "error": play_err}
        if self.player.alive():
            st["volume"] = self.player.prop("volume")
            if 0 <= pos < len(q):
                idle = bool(self.player.prop("idle-active"))
                if loading or not idle:
                    s = q[pos]
                    dur = self.player.prop("duration") or (s.get("duration") or 0) / 1000
                    p = self.player.prop("time-pos") or 0
                    paused = bool(self.player.prop("pause"))
                    st.update({"status": "playing" if (loading or not paused) else "paused",
                               "title": f"{s.get('name')} - {s.get('artist')}", "songName": s.get("name"), "songArtist": s.get("artist"),
                               "position": round(p, 2), "duration": round(dur or 0, 2),
                               "progress": f"{M.hms(p)} / {M.hms(dur)}", "songId": s.get("id"), "cover": s.get("cover"),
                               "trial": bool(s.get("trial"))})
        return st

    def play(self, sid, _original_id=None) -> dict:
        songs, privs = self.detail([sid])
        if not songs:
            raise CliError("歌曲不存在")
        with self.lock:
            self.q, self.pos = [self.row(songs[0], privs[0] if privs else None)], 0
        self._start()
        return {"ok": True, "state": self._wait_loaded()}

    def play_query(self, q: str, artist: str = "") -> dict:
        d = self.api("/search", keywords=q, type=1, limit=15)
        songs = (d.get("result") or {}).get("songs") or []
        rows = self._rows(songs)
        ok = [r for r in rows if r["playable"]]
        if artist:
            narrowed = [r for r in ok if artist.lower() in (r["artist"] or "").lower()]
            ok = narrowed or ok
        if not ok:
            raise CliError(f"「{q}」没有可播放的版本（无版权 / 无音源）")
        with self.lock:
            self.q, self.pos = [ok[0]], 0
        self._start()
        return {"ok": True, "song": ok[0], "state": self._wait_loaded()}

    def pause(self) -> dict:
        if not self.player.alive() or self.player.prop("idle-active"):
            raise CliError("没有在播放")
        self.player.set("pause", True)
        return {"ok": True, "message": "已暂停播放"}

    def resume(self) -> dict:
        with self.lock:
            empty = not self.q
        if empty:
            raise CliError("队列为空，先点一首歌")
        if not self.player.alive() or self.player.prop("idle-active"):
            self._start()
            return {"ok": True, "message": "已恢复播放", "state": self._wait_loaded()}
        self.player.set("pause", False)
        return {"ok": True, "message": "已恢复播放"}

    def stop(self) -> dict:
        if self.player.alive():
            self.player.cmd(["stop"])
            self.player.set("pause", False)
        with self.lock:
            self.q, self.pos, self._loading, self._play_err = [], -1, False, None
        self._save()
        return {"ok": True, "message": "已停止播放"}

    def next(self) -> dict:
        with self.lock:
            if not self.q:
                raise CliError("队列为空")
            if self.mode == "one":      # break out of single-loop on an explicit "next"
                self._set_mode("list")
        self._advance(1)
        return {"ok": True, "state": self.state()}

    def prev(self) -> dict:
        with self.lock:
            if not self.q:
                raise CliError("队列为空")
        if (self.player.prop("time-pos") or 0) > 3:
            self.player.cmd(["seek", 0, "absolute"])
            return {"ok": True, "state": self.state()}
        self._advance(-1)
        return {"ok": True, "state": self.state()}

    def seek(self, seconds: float) -> dict:
        if not self.player.alive():
            raise CliError("没有在播放")
        self.player.cmd(["seek", seconds, "absolute"])
        return {"ok": True}

    def volume(self, level: int) -> dict:
        self.player.ensure()
        self.player.set("volume", level)
        return {"ok": True, "volume": level}

    def _set_mode(self, mode: str) -> None:
        with self.lock:
            self.mode = mode
        self._apply_mode()
        self._save()

    def set_mode(self, mode: str) -> dict:
        self._set_mode(mode)
        return {"ok": True, "mode": mode, "label": M.MODE_NAMES[mode]}

    def queue(self) -> dict:
        with self.lock:
            items = [dict(r, index=i + 1, current=(i == self.pos)) for i, r in enumerate(self.q)]
            return {"items": items, "queue": None, "current": self.pos, "total": len(items)}

    def queue_add(self, sid, _original_id=None, nxt=False) -> dict:
        songs, privs = self.detail([sid])
        if not songs:
            raise CliError("歌曲不存在")
        r = self.row(songs[0], privs[0] if privs else None)
        with self.lock:
            if self.pos < 0:
                self.q, self.pos = [r], 0
                start = True
            else:
                self.q.insert(self.pos + 1, r) if nxt else self.q.append(r)
                start = not self.player.alive() or bool(self.player.prop("idle-active"))
        if start:
            self._start()
        self._save()
        return {"ok": True, "message": "已加入队列" if not start else "已开始播放", "state": self.state()}

    def queue_clear(self) -> dict:
        return self.stop()

    def queue_jump(self, index: int) -> dict:
        with self.lock:
            if not (0 <= index < len(self.q)):
                raise CliError("队列里没有这一首")
            self.pos = index
        self._start()
        return {"ok": True, "state": self._wait_loaded()}

    # ───────────────────────── library ─────────────────────────
    def search(self, q: str, limit: int) -> dict:
        d = self.api("/search", keywords=q, type=1, limit=limit)
        songs = (d.get("result") or {}).get("songs") or []
        rows = self._rows(songs)
        return {"total": (d.get("result") or {}).get("songCount"), "playable": sum(1 for r in rows if r["playable"]), "songs": rows}

    def _require_uid(self) -> int:
        if self._uid is None:
            a = self.account()
            if not a.get("logged_in"):
                raise CliError("社区后端未登录：在「后端与账号」页扫码登录")
            self._uid = a["uid"]
        return self._uid

    def _tracks(self, pid, limit: int) -> tuple:
        d = self.api("/playlist/track/all", id=pid, limit=limit, offset=0)
        return d.get("songs") or [], d.get("privileges") or []

    def liked(self, limit: int) -> dict:
        uid = self._require_uid()
        pls = self.api("/user/playlist", uid=uid, limit=100).get("playlist") or []
        fav = next((p for p in pls if p.get("specialType") == 5), None) or (pls[0] if pls else None)
        if not fav:
            raise CliError("没有找到红心歌单")
        songs, privs = self._tracks(fav["id"], limit)
        rows = self._rows(songs, privs, liked=True)
        return {"playlist": self.prow(fav), "songs": rows, "playable": sum(1 for r in rows if r["playable"])}

    def daily(self, limit: int) -> dict:
        d = self.api("/recommend/songs", limit=limit)
        data = d.get("data") or {}
        songs = data.get("dailySongs") or d.get("recommend") or []
        return {"songs": self._rows(songs)}

    def fm(self, limit: int) -> dict:
        songs = self.api("/personal_fm", limit=limit).get("data") or []
        return {"songs": self._rows(songs, privs=[])}   # FM items carry no privilege; resolve on play

    def lyric(self, sid) -> dict:
        d = self.api("/lyric", id=sid)
        lines = parse_lrc((d.get("lrc") or {}).get("lyric"))
        tl = {round(x["t"], 2): x["text"] for x in parse_lrc((d.get("tlyric") or {}).get("lyric"))}
        for ln in lines:
            ln["trans"] = tl.get(round(ln["t"], 2))
        return {"songId": sid, "lines": lines, "pureMusic": bool(d.get("nolyric")) or not lines}

    def like(self, sid) -> dict:
        self.api("/like", id=sid, like="true")
        return {"ok": True, "message": "已红心"}

    def unlike(self, sid) -> dict:
        self.api("/like", id=sid, like="false")
        return {"ok": True, "message": "已取消红心"}

    def playlists(self, kind: str) -> dict:
        uid = self._require_uid()
        pls = self.api("/user/playlist", uid=uid, limit=100).get("playlist") or []
        mine = [p for p in pls if (p.get("creator") or {}).get("userId") == uid]
        other = [p for p in pls if (p.get("creator") or {}).get("userId") != uid]
        return {"playlists": [self.prow(p) for p in (mine if kind == "created" else other)]}

    def playlist(self, pid, limit: int) -> dict:
        info = self.api("/playlist/detail", id=pid).get("playlist") or {}
        songs, privs = self._tracks(pid, limit)
        rows = self._rows(songs, privs)
        return {"playlist": self.prow(info), "songs": rows, "playable": sum(1 for r in rows if r["playable"])}

    def playlist_play(self, pid) -> dict:
        songs, privs = self._tracks(pid, 1000)
        rows = [r for r in self._rows(songs, privs) if r["playable"]]
        if not rows:
            raise CliError("这个歌单没有可播的歌")
        with self.lock:
            self.q, self.pos = rows, 0
        self._start()
        return {"ok": True, "state": self._wait_loaded()}

    def playlist_create(self, name: str, privacy=None) -> dict:
        d = self.api("/playlist/create", name=name, privacy=10 if privacy else 0)
        pl = d.get("playlist") or d.get("id") or {}
        return {"ok": True, "id": pl.get("id") if isinstance(pl, dict) else pl, "name": name}

    def playlist_add(self, pid, ids: list) -> dict:
        d = self.api("/playlist/tracks", op="add", pid=pid, tracks=",".join(map(str, ids)))
        b = d.get("body") or d
        if b.get("status") is False or (b.get("code") not in (200, None) and b.get("status") is None):
            raise CliError(str(b.get("message") or b.get("body") or "加入歌单失败"))
        return {"ok": True, "message": f"已加入 {len(ids)} 首"}

    def playlist_remove(self, pid, ids: list) -> dict:
        d = self.api("/playlist/tracks", op="del", pid=pid, tracks=",".join(map(str, ids)))
        b = d.get("body") or d
        if b.get("status") is False or (b.get("code") not in (200, None) and b.get("status") is None):
            raise CliError(str(b.get("message") or b.get("body") or "从歌单移除失败"))
        return {"ok": True, "message": f"已移除 {len(ids)} 首"}

    def history(self, limit: int) -> dict:
        lst = (self.api("/record/recent/song", limit=limit).get("data") or {}).get("list") or []
        songs = [x.get("data") or {} for x in lst if isinstance(x.get("data"), dict) and (x["data"]).get("id")]
        return {"songs": self._rows(songs)}

    # ───────────────────────── account ─────────────────────────
    def account(self) -> dict:
        d = self.api("/user/account")
        data = d.get("data") or {}
        acc = d.get("account") or data.get("account")
        prof = d.get("profile") or data.get("profile") or {}
        if not acc or not acc.get("id"):
            self._uid = None
            return {"logged_in": False, "backend": self.id, "message": "未登录"}
        self._uid = acc.get("id")
        return {"logged_in": True, "backend": self.id, "uid": acc.get("id"), "nickname": prof.get("nickname"),
                "avatar": prof.get("avatarUrl"), "vipType": acc.get("vipType")}

    def login_qr(self) -> dict:
        key = (self.api("/login/qr/key").get("data") or {}).get("unikey")
        if not key:
            raise CliError("没有拿到二维码 key")
        d = self.api("/login/qr/create", key=key, qrimg="true", qrurl="true").get("data") or {}
        return {"key": key, "url": d.get("qrurl"), "img": d.get("qrimg") or None}

    def login_status(self, key: str | None = None) -> dict:
        if not key:
            raise CliError("缺少 key")
        d = self.api("/login/qr/check", key=key)
        code = d.get("code")
        if code == 803:
            if d.get("cookie"):
                self._save_cookie(d["cookie"])
            self._uid = None
            return {"status": "ok", "message": d.get("message") or "授权登陆成功"}
        if code == 800:
            return {"status": "expired", "message": "二维码已过期，请重新获取"}
        return {"status": "scanned" if code == 802 else "waiting", "message": d.get("message") or ""}

    def login_refresh(self) -> dict:
        if not self.cookie():
            raise CliError("尚未登录")
        d = self.api("/login/refresh")
        if d.get("cookie"):
            self._save_cookie(d["cookie"])
        return {"ok": True, "message": d.get("message") or "cookie 已刷新"}

    def logout(self) -> dict:
        if self.cookie():
            try:
                self.api("/logout")
            except CliError:
                pass
        self._uid = None
        try:
            C.COOKIE_FILE.unlink()
        except OSError:
            pass
        return {"ok": True, "message": "已退出登录（cookie 已删除）"}

    def raw(self, path: str) -> dict:
        """Pass-through to the local API server, e.g. `/song/url/v1?id=3446271874&level=hires`."""
        p, _, qs = path.partition("?")
        params = {k: v[0] for k, v in urllib.parse.parse_qs(qs, keep_blank_values=True).items()}
        return self.api(p, **params)
