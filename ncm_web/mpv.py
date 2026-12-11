"""mpv control over its JSON IPC socket.

Both backends talk to an mpv instance, but not the same one: the official backend drives the
mpv that ncm-cli spawns (socket under ~/.config/ncm-cli), the community backend owns an idle
mpv instance it spawns itself (socket under ~/.ncm-web).
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

# play mode → (loop-file, loop-playlist, shuffle) — what mpv's own properties should say
MODES = {
    "list":    (False, True,  False),
    "one":     (True,  False, False),
    "shuffle": (False, True,  True),
}
MODE_NAMES = {"list": "列表循环", "one": "单曲循环", "shuffle": "随机播放"}


def hms(sec) -> str:
    s = int(sec or 0)
    return f"{s // 60}:{s % 60:02d}"


def send(sock: Path, cmd: list, timeout: float = 2.0):
    """One JSON command over the socket → (ok, data). (False, None) when mpv is unreachable.

    Events can interleave with the reply on the same connection, so the *reply* is the line
    carrying an `error` key — not simply the first line.
    """
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock))
            s.sendall((json.dumps({"command": cmd}) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            for ln in buf.decode("utf-8", "replace").splitlines():
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(r, dict) and "error" in r:
                    return (r.get("error") == "success"), r.get("data")
    except (OSError, ValueError):
        pass
    return False, None


def prop(sock: Path, name: str):
    return send(sock, ["get_property", name])[1]


def alive(sock: Path) -> bool:
    return sock.exists() and send(sock, ["get_property", "pid"])[0]


def mode_of(sock: Path) -> str:
    """Read the play mode back from mpv's properties (official backend: mpv is the source of truth)."""
    lf, lp, sh = prop(sock, "loop-file"), prop(sock, "loop-playlist"), prop(sock, "shuffle")
    if lf is None and lp is None:
        return "list"  # mpv not running — report the default
    if lf:
        return "one"
    if sh:
        return "shuffle"
    return "list"


class Player:
    """An idle mpv instance this process spawns on demand, plus an event reader thread.

    `on_event(event_dict)` runs on the reader thread — keep it quick and exception-free.
    """

    def __init__(self, sock: Path, log: Path, binary: str = ""):
        self.sock, self.log = sock, log
        self.bin = binary or shutil.which("mpv") or "mpv"
        self.on_event = None
        self._proc = None
        self._lock = threading.Lock()
        self._thread = None

    def alive(self) -> bool:
        ok = alive(self.sock)
        if ok:
            self._watch()
        return ok

    def cmd(self, cmd: list, timeout: float = 2.0):
        return send(self.sock, cmd, timeout)

    def prop(self, name: str):
        return prop(self.sock, name)

    def set(self, name: str, value) -> bool:
        return self.cmd(["set_property", name, value])[0]

    def ensure(self) -> None:
        """Spawn mpv if the socket is not answering. Global ~/.config/mpv/mpv.conf still applies."""
        with self._lock:
            if self.alive():
                return
            if shutil.which(self.bin) is None and not os.path.exists(self.bin):
                raise RuntimeError("mpv 未安装：brew install mpv（或 apt install mpv）")
            self.sock.parent.mkdir(parents=True, exist_ok=True)
            if self.sock.exists():
                self.sock.unlink()  # stale socket from a crashed instance
            with open(self.log, "a") as lf:
                self._proc = subprocess.Popen(
                    [self.bin, "--no-video", "--really-quiet", "--no-terminal", "--idle=yes",
                     f"--input-ipc-server={self.sock}"],
                    stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT,
                    start_new_session=True)
        for _ in range(60):
            if self.alive():
                return
            time.sleep(0.1)
        raise RuntimeError("mpv 启动超时（看 " + str(self.log) + "）")

    def _watch(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        t = threading.Thread(target=self._reader, daemon=True, name="mpv-events")
        t.start()
        self._thread = t

    def _reader(self) -> None:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.connect(str(self.sock))
                f = s.makefile("rb")
                for ln in f:
                    try:
                        ev = json.loads(ln)
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and "event" in ev and self.on_event:
                        try:
                            self.on_event(ev)
                        except Exception:  # noqa: BLE001 — never let a callback kill the reader
                            pass
        except OSError:
            pass  # mpv went away; ensure() starts a fresh reader next time
