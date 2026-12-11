"""Paths and the on-disk config (~/.ncm-web/config.json).

Everything ncm-web writes lives under one directory so uninstalling is `rm -rf ~/.ncm-web`:
  config.json   settings (only non-default keys are stored)
  cookie.txt    MUSIC_U cookie for the community backend — a full-account credential, 0600
  api-enhanced/ clone of NeteaseCloudMusicApiEnhanced/api-enhanced (community backend)
  mpv.sock      IPC socket of the mpv instance the community backend owns
  queue.json    the community backend's play queue (survives a restart)
  *.log
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def home() -> Path:
    return Path(os.environ.get("NCM_WEB_HOME") or (Path.home() / ".ncm-web"))


HOME = home()
CONFIG_FILE = HOME / "config.json"
COOKIE_FILE = HOME / "cookie.txt"
LOG_FILE = HOME / "ncm-web.log"
API_DIR = HOME / "api-enhanced"
MPV_SOCK = HOME / "mpv.sock"
QUEUE_FILE = HOME / "queue.json"

BACKEND_IDS = ("official", "community")
QUALITIES = {
    "standard": "标准 128k",
    "higher": "较高 192k",
    "exhigh": "极高 320k",
    "lossless": "无损 FLAC",
    "hires": "Hi-Res",
    "jymaster": "超清母带",
}

DEFAULTS = {
    "backend": "community",      # "official" = NetEase's ncm-cli, "community" = api-enhanced
    "host": "127.0.0.1",         # 0.0.0.0 exposes the UI to the LAN (it drives a logged-in account)
    "port": 8766,
    "token": "",                 # optional bearer token, e.g. when bound to 0.0.0.0
    "api_port": 8767,            # community backend's local api-enhanced server (always 127.0.0.1)
    "quality": "exhigh",         # community backend: song/url/v1 level
    "node_bin": "",              # community backend: override the node binary
    "mpv_bin": "",               # override the mpv binary
    "speaker_state": "http://127.0.0.1:8765/state",   # hermes-minitoo status daemon (optional)
    "service": {"cmd": []},      # written by install.sh: how to (re)start ncm-web, used by the CLI
}


def load() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text("utf-8")))
        except ValueError:
            pass
    for env, key in (("NCM_WEB_HOST", "host"), ("NCM_WEB_PORT", "port"), ("NCM_WEB_TOKEN", "token"), ("NCM_BACKEND", "backend")):
        v = os.environ.get(env)
        if v:
            cfg[key] = int(v) if key == "port" else v
    return cfg


def save(patch: dict) -> dict:
    cfg = load()
    cfg.update(patch)
    HOME.mkdir(parents=True, exist_ok=True)
    stored = {k: v for k, v in cfg.items() if v != DEFAULTS.get(k)}
    CONFIG_FILE.write_text(json.dumps(stored, ensure_ascii=False, indent=2) + "\n", "utf-8")
    os.chmod(CONFIG_FILE, 0o600)
    return cfg
