"""Official backend: NetEase's own `@music163/ncm-cli` (open-platform API).

ncm-cli does the playing itself — it spawns an mpv instance (socket under ~/.config/ncm-cli)
and resolves the stream through NetEase's *open platform*, whose grant check is independent of
what the phone app allows: VIP-only and single-purchase tracks come back `visible:false` even for
a paying account. That is a property of the official API, not something this layer can fix —
which is exactly why the community backend exists.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from . import mpv as M

CLI_TIMEOUT = 60


class CliError(Exception):
    pass


class OfficialBackend:
    id = "official"
    name = "官方 ncm-cli"
    summary = "网易云官方开放平台 API（@music163/ncm-cli）。稳定、合规，但开放平台的授权判定与手机 App 不同：VIP 专属、单曲付费曲目会标为不可播，哪怕你是会员。需要自行申请开发者 API Key。"
    has_cli = True

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.sock = Path.home() / ".config" / "ncm-cli" / "mpv.sock"
        self.app_log = Path.home() / ".config" / "ncm-cli" / "app.log"
        self._covers: dict = {}   # encryptedId → (cover url, fetched_at)

    # ───────────────────────── ncm-cli plumbing ─────────────────────────
    def raw_cli(self, *args: str, timeout: int = CLI_TIMEOUT) -> dict:
        """Run ncm-cli with --output json and return the parsed object as-is (failures included).

        The CLI occasionally emits nothing at all while its player daemon reconnects, so a
        missing JSON body is retried once before it is treated as an error.
        """
        cmd = ["ncm-cli", *args, "--output", "json"]
        last_msg = ""
        for attempt in (0, 1):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            except FileNotFoundError:
                raise CliError("ncm-cli 未安装：npm install -g @music163/ncm-cli") from None
            except subprocess.TimeoutExpired:
                raise CliError(f"ncm-cli 超时（{timeout}s）：{' '.join(args[:2])}") from None
            out = r.stdout or ""
            i = out.find("{")
            if i >= 0:
                try:
                    return json.loads(out[i:])
                except ValueError:
                    last_msg = "ncm-cli 输出不是合法 JSON"
            else:
                last_msg = (out.strip() or r.stderr.strip() or "ncm-cli 没有返回 JSON")[:300]
            if attempt == 0:
                time.sleep(0.4)
        raise CliError(last_msg)

    def cli(self, *args: str, timeout: int = CLI_TIMEOUT) -> dict:
        """Like raw_cli, but turns {success:false} / code≠200 into CliError."""
        return self.ok(self.raw_cli(*args, timeout=timeout))

    @staticmethod
    def ok(obj: dict):
        if obj.get("success") is False:
            raise CliError(str(obj.get("message") or "操作失败"))
        if "code" in obj and obj.get("code") not in (200, "200"):
            raise CliError(str(obj.get("message") or f"接口返回 code={obj.get('code')}"))
        return obj

    def _mpv(self, cmd: list, timeout: float = 2.0):
        return M.send(self.sock, cmd, timeout)[1] if self.sock.exists() else None

    # ───────────────────────── rows ─────────────────────────
    @staticmethod
    def _artists(s: dict) -> str:
        return ", ".join(str(a.get("name") or "") for a in (s.get("fullArtists") or s.get("artists") or []) if isinstance(a, dict))

    def row(self, s: dict) -> dict:
        """One compact track row for the UI. `playable` is NetEase's `visible` flag."""
        oid = s.get("originalId")
        return {
            "id": s.get("id"),
            "originalId": oid,
            "name": s.get("name"),
            "artist": self._artists(s),
            "album": (s.get("album") or {}).get("name") if isinstance(s.get("album"), dict) else s.get("albumName"),
            "duration": s.get("duration"),
            "playable": bool(s.get("visible")),
            "br": s.get("maxBrLevel"),
            "liked": s.get("liked"),
            "cover": s.get("coverImgUrl"),
            "url": f"https://music.163.com/#/song?id={oid}",
        }

    @staticmethod
    def prow(p: dict) -> dict:
        oid = p.get("originalId")
        return {
            "id": p.get("id"), "originalId": oid, "name": p.get("name"),
            "trackCount": p.get("trackCount"), "playCount": p.get("playCount"),
            "cover": p.get("coverImgUrl"), "creator": p.get("creatorNickName"),
            "url": f"https://music.163.com/#/playlist?id={oid}",
        }

    # ───────────────────────── playback ─────────────────────────
    def state(self) -> dict:
        st = dict(self.cli("state").get("state") or {})
        st["mode"] = M.mode_of(self.sock)
        st["volume"] = M.prop(self.sock, "volume") if self.sock.exists() else None
        # ncm-cli only reports "name - artist" as one string — split on the last separator
        title = st.get("title") or ""
        if " - " in title:
            st["songName"], _, st["songArtist"] = title.rpartition(" - ")
        # ncm-cli's state carries no cover / song id — recover the id from the queue's current row,
        # then cache the cover lookup so a 2 s poll doesn't hit the API every time.
        try:
            q = self.cli("queue").get("queue") or []
            cur = next((x for x in q if x.get("current")), None)
            m = re.search(r"([0-9A-Fa-f]{32})", (cur or {}).get("label") or "")
            if m:
                sid = m.group(1)
                st["songId"] = sid
                hit = self._covers.get(sid)
                if hit is None or time.time() - hit[1] > 3600:
                    info = None
                    try:
                        info = (self.cli("search", "song", "--keyword", st.get("title") or "", "--limit", "1")
                                .get("data", {}).get("records") or [])
                    except CliError:
                        pass
                    cover = (info[0].get("coverImgUrl") if info else None) or ""
                    self._covers[sid] = hit = (cover, time.time())
                st["cover"] = hit[0] or None
        except CliError:
            pass
        return st

    def _wait_playing(self, prev_title, name: str, timeout: float = 18.0) -> dict:
        """`play` returning success proves nothing — poll until mpv really reports playing."""
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            time.sleep(1)
            try:
                last = self.cli("state").get("state") or {}
            except CliError:
                continue   # a single unreadable poll is not a failure; the daemon may be reconnecting
            title = last.get("title") or ""
            if last.get("status") == "playing" and (name in title or (prev_title is not None and title != prev_title)):
                return last
            if last.get("status") == "stopped" and not last.get("queueLength"):
                break
        detail = ""
        if self.app_log.exists():
            for ln in self.app_log.read_text("utf-8", "replace").splitlines()[-40:]:
                if "获取失败" in ln or "已跳过" in ln:
                    detail = ln.strip()[:200]
                    break
        raise CliError(f"「{name or '这首歌'}」没能开始播放（接口标为可播，但服务端没给音源）{(' — ' + detail) if detail else ''}")

    def play(self, sid: str, original_id=None) -> dict:
        if not sid or not original_id:
            raise CliError("缺少 encryptedId / originalId")
        prev = (self.cli("state").get("state") or {}).get("title")
        self.cli("play", "--song", "--encrypted-id", sid, "--original-id", str(original_id))
        return {"ok": True, "state": self._wait_playing(prev, "")}

    def play_query(self, q: str, artist: str = "") -> dict:
        d = self.cli("search", "song", "--keyword", q, "--limit", "15").get("data") or {}
        recs = [s for s in (d.get("records") or []) if s.get("visible")]
        if artist:
            narrowed = [s for s in recs if artist.lower() in self._artists(s).lower()]
            recs = narrowed or recs
        if not recs:
            raise CliError(f"「{q}」没有可播放的版本（无版权 / 无音源）")
        s = recs[0]
        prev = (self.cli("state").get("state") or {}).get("title")
        self.cli("play", "--song", "--encrypted-id", s["id"], "--original-id", str(s["originalId"]))
        st = self._wait_playing(prev, s["name"])
        return {"ok": True, "song": self.row(s), "state": st}

    def _simple(self, name: str) -> dict:
        r = self.cli(name)
        return {"ok": True, "message": r.get("message")}

    def pause(self): return self._simple("pause")
    def resume(self): return self._simple("resume")
    def stop(self): return self._simple("stop")
    def next(self): return self._simple("next")
    def prev(self): return self._simple("prev")

    def seek(self, seconds: float) -> dict:
        self.cli("seek", str(int(seconds)))
        return {"ok": True}

    def volume(self, level: int) -> dict:
        self.cli("volume", str(level))
        return {"ok": True, "volume": level}

    def set_mode(self, mode: str) -> dict:
        lf, lp, sh = M.MODES[mode]
        if self.sock.exists():
            self._mpv(["set_property", "loop-file", "yes" if lf else "no"])
            self._mpv(["set_property", "loop-playlist", "yes" if lp else "no"])
            self._mpv(["set_property", "shuffle", "yes" if sh else "no"])
        return {"ok": True, "mode": mode, "label": M.MODE_NAMES[mode]}

    def queue(self) -> dict:
        raw = self.cli("queue")
        items = []
        for x in raw.get("queue") or []:
            label = x.get("label") or ""
            items.append({"index": x.get("index"), "current": bool(x.get("current")),
                          "id": label.split(" | ")[0].strip() or None, "title": label, "raw": x})
        return {"queue": raw.get("queue") or [], "items": items, "current": next((i for i, x in enumerate(items) if x["current"]), -1), "total": raw.get("total", len(items))}

    def queue_add(self, sid: str, original_id, nxt=False) -> dict:
        args = ["queue", "add", "--encrypted-id", sid, "--original-id", str(original_id)]
        if nxt:
            args.append("--next")
        return self.cli(*args)

    def queue_clear(self) -> dict:
        return self.cli("queue", "clear")

    # ───────────────────────── library ─────────────────────────
    def search(self, q: str, limit: int) -> dict:
        d = self.cli("search", "song", "--keyword", q, "--limit", str(limit)).get("data") or {}
        recs = d.get("records") or []
        return {"total": d.get("recordCount"), "playable": sum(1 for s in recs if s.get("visible")),
                "songs": [self.row(s) for s in recs]}

    def liked(self, limit: int) -> dict:
        fav = self.cli("user", "favorite").get("data") or {}
        if not fav.get("id"):
            raise CliError("没有找到红心歌单")
        tracks = self.cli("playlist", "tracks", "--playlistId", fav["id"], "--limit", str(limit)).get("data") or []
        songs = [self.row(s) for s in tracks]
        return {"playlist": self.prow(fav), "songs": songs, "playable": sum(1 for s in songs if s["playable"])}

    def daily(self, limit: int) -> dict:
        recs = self.cli("recommend", "daily", "--limit", str(limit)).get("data") or []
        return {"songs": [self.row(s) for s in recs]}

    def fm(self, limit: int) -> dict:
        # NetEase's roaming endpoint returns HTTP 400 unless type+code are present, but accepts any
        # value as "the default scene" — so unknown scenes still yield songs.
        recs = self.cli("recommend", "fm", "--type", "default", "--code", "default", "--limit", str(limit)).get("data") or []
        return {"songs": [self.row(s) for s in recs]}

    def lyric(self, sid: str) -> dict:
        d = self.cli("song", "lyric", "--songId", sid).get("data") or {}
        lines = []
        for ln in (d.get("lyric") or "").splitlines():
            if "]" in ln and "[" in ln:
                tag, _, text = ln.partition("]")
                t = tag.strip("[").split(":")
                try:
                    sec = int(t[0]) * 60 + float(t[1])
                except (ValueError, IndexError):
                    continue
                if text.strip():
                    lines.append({"t": sec, "text": text.strip()})
        lines.sort(key=lambda x: x["t"])
        return {"songId": sid, "lines": lines, "pureMusic": d.get("pureMusic")}

    def like(self, sid: str) -> dict:
        return self.cli("song", "like", "--songId", sid)

    def unlike(self, sid: str) -> dict:
        return self.cli("song", "dislike", "--songId", sid)

    def playlists(self, kind: str) -> dict:
        d = self.cli("playlist", kind, "--limit", "100").get("data") or []
        if isinstance(d, dict):
            d = d.get("records") or d.get("playlists") or []
        return {"playlists": [self.prow(p) for p in d]}

    def playlist(self, pid: str, limit: int) -> dict:
        info = self.cli("playlist", "get", "--playlistId", pid).get("data") or {}
        tracks = self.cli("playlist", "tracks", "--playlistId", pid, "--limit", str(limit)).get("data") or []
        songs = [self.row(s) for s in tracks]
        return {"playlist": self.prow(info), "songs": songs, "playable": sum(1 for s in songs if s["playable"])}

    def playlist_play(self, pid: str) -> dict:
        info = self.cli("playlist", "get", "--playlistId", pid).get("data") or {}
        prev = (self.cli("state").get("state") or {}).get("title")
        self.cli("play", "--playlist", "--encrypted-id", pid, "--original-id", str(info.get("originalId") or ""))
        return {"ok": True, "state": self._wait_playing(prev, "", timeout=25)}

    def playlist_create(self, name: str, privacy=None) -> dict:
        args = ["playlist", "create", "--name", name]
        if privacy:
            args += ["--privacy", str(privacy)]
        return self.cli(*args)

    def playlist_add(self, pid: str, ids: list) -> dict:
        return self.cli("playlist", "add", "--playlistId", pid, "--songIds", ",".join(map(str, ids)))

    def playlist_remove(self, pid: str, ids: list) -> dict:
        return self.cli("playlist", "remove", "--playlistId", pid, "--songIds", ",".join(map(str, ids)))

    def history(self, limit: int) -> dict:
        d = self.cli("user", "history", "--limit", str(limit)).get("data") or {}
        recs = d.get("songListVo") if isinstance(d, dict) else d
        return {"songs": [self.row(s) for s in (recs or [])]}

    # ───────────────────────── account ─────────────────────────
    def account(self) -> dict:
        d = self.raw_cli("login", "--check")
        if d.get("success") is False:
            return {"logged_in": False, "backend": self.id, "message": d.get("message")}
        try:
            info = self.cli("user", "info").get("data") or {}
        except CliError:
            info = {}
        # ncm-cli's user info: {originalId (numeric uid), id (encrypted), nickname, avatarUrl, vipDetail}
        return {"logged_in": True, "backend": self.id,
                "uid": info.get("originalId") or info.get("userId") or info.get("uid"),
                "nickname": info.get("nickname"), "avatar": info.get("avatarUrl"),
                "vipType": 1 if info.get("vipDetail") else 0}

    def login_qr(self) -> dict:
        d = self.cli("login", "--background")
        url = d.get("qrCodeUrl") or d.get("clickableUrl")
        if not url:
            raise CliError(str(d.get("message") or "没有拿到二维码"))
        return {"url": url, "img": None, "key": None, "message": d.get("message")}

    def login_status(self, _key=None) -> dict:
        d = self.raw_cli("login", "--check")
        return {"status": "ok" if d.get("success") else "waiting", "message": d.get("message")}

    def login_refresh(self) -> dict:
        raise CliError("官方后端的登录态由 ncm-cli 自己维护，不需要刷新")

    def logout(self) -> dict:
        r = self.cli("logout")
        return {"ok": True, "message": r.get("message")}

    def raw(self, args: list) -> dict:
        return self.cli(*args)
