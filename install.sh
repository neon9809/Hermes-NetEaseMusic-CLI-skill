#!/usr/bin/env bash
# ncm-web installer: writes ~/.ncm-web/config.json, installs the chosen backend's deps,
# registers a launchd user agent (macOS) and optionally installs the Hermes skill.
#
#   ./install.sh              interactive
#   ./install.sh -y           accept defaults (or the NCM_* env vars below)
#
# Env overrides: NCM_BACKEND=community|official  NCM_HOST=127.0.0.1|0.0.0.0
#                NCM_PORT=8766  NCM_SKILL=1|0  NCM_AGENT=1|0
set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOME_DIR="${NCM_WEB_HOME:-$HOME/.ncm-web}"
CONFIG="$HOME_DIR/config.json"
LABEL="io.github.neon9809.Hermes-NetEaseMusic-CLI-skill"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
API_REPO="https://github.com/NeteaseCloudMusicApiEnhanced/api-enhanced"
YES=0
[ "${1:-}" = "-y" ] && YES=1

say()  { printf '\033[36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[x]\033[0m %s\n' "$*"; exit 1; }

ask() { # ask <var> <prompt> <default>
  local __var="$1" __prompt="$2" __def="$3" __ans=""
  if [ "$YES" -eq 1 ]; then eval "$__var=\"\$__def\""; return; fi
  printf '%s [%s]: ' "$__prompt" "$__def"
  read -r __ans || true
  eval "$__var=\"\${__ans:-\$__def}\""
}

# ── existing config becomes the default, so re-running never silently flips a setting ──
cur() { python3 - "$CONFIG" "$1" "$2" <<'PY'
import json,sys
path,key,default=sys.argv[1],sys.argv[2],sys.argv[3]
try: v=json.load(open(path)).get(key, default)
except Exception: v=default
print(v if v not in (None,"") else default)
PY
}
DEF_BACKEND="${NCM_BACKEND:-$(cur backend community)}"
DEF_HOST="${NCM_HOST:-$(cur host 127.0.0.1)}"
DEF_PORT="${NCM_PORT:-$(cur port 8766)}"

say "Hermes-NetEaseMusic-CLI-skill 安装器"
say "运行时目录：$HOME_DIR"

# ── dependency checks ──
command -v python3 >/dev/null || die "需要 python3（≥ 3.9）；macOS 自带 /usr/bin/python3 即可"
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' \
  || die "python3 版本过低：$(python3 -V)"
command -v mpv >/dev/null || warn "没找到 mpv —— brew install mpv（或者 apt install mpv）"
if ! command -v mpv >/dev/null; then
  say "mpv 是播放后端，没有它不会有声音。装好后再跑一次本脚本即可。"
fi

ask BACKEND "后端 [community=曲库全(推荐) / official=官方CLI,放不了VIP与单曲付费曲目]" "$DEF_BACKEND"
case "$BACKEND" in community|official) ;; *) die "后端只能是 community 或 official" ;; esac
ask HOST "绑定地址 [0.0.0.0=局域网可访问 / 127.0.0.1=仅本机]" "$DEF_HOST"
ask PORT "端口" "$DEF_PORT"
ask DO_SKILL "同时把技能装进 ~/.hermes/skills/smart-home/music-playback? [1/0]" "${NCM_SKILL:-1}"
ask DO_AGENT "注册 launchd 开机自启（仅 macOS）? [1/0]" "${NCM_AGENT:-1}"

# ── backend deps ──
if [ "$BACKEND" = community ]; then
  command -v node >/dev/null || die "社区后端需要 Node ≥ 22：brew install node"
  NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
  [ "${NODE_MAJOR:-0}" -ge 22 ] || die "Node 版本 $(node -v) 太旧，社区后端要求 ≥ 22"
  if [ ! -f "$HOME_DIR/api-enhanced/app.js" ]; then
    say "clone api-enhanced → $HOME_DIR/api-enhanced"
    mkdir -p "$HOME_DIR"
    git clone --depth 1 "$API_REPO" "$HOME_DIR/api-enhanced" || die "clone 失败"
  else
    say "api-enhanced 已存在，跳过 clone"
  fi
  if [ ! -d "$HOME_DIR/api-enhanced/node_modules" ]; then
    say "安装 api-enhanced 运行依赖"
    if command -v pnpm >/dev/null; then
      (cd "$HOME_DIR/api-enhanced" && pnpm install --prod) || die "pnpm install 失败"
    elif command -v npm >/dev/null; then
      (cd "$HOME_DIR/api-enhanced" && npm install --omit=dev) || die "npm install 失败"
    else
      die "需要 pnpm 或 npm：npm i -g pnpm"
    fi
  else
    say "api-enhanced 依赖已安装，跳过"
  fi
else
  command -v ncm-cli >/dev/null || warn "没找到 ncm-cli —— npm install -g @music163/ncm-cli"
  warn "官方后端需要自备开发者 API Key：ncm-cli config set appId / privateKey（见 README「登录」）"
fi

# ── config.json ──
mkdir -p "$HOME_DIR"
chmod 700 "$HOME_DIR" 2>/dev/null || true
python3 - "$CONFIG" "$BACKEND" "$HOST" "$PORT" "$REPO" <<'PY'
import json, os, sys
path, backend, host, port, repo = sys.argv[1:6]
try:
    cfg = json.load(open(path))
except Exception:
    cfg = {}
cfg.update({
    "backend": backend,
    "host": host,
    "port": int(port),
    "service": {"cmd": [sys.executable or "python3", os.path.join(repo, "scripts", "ncm-web.py")]},
})
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "w") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
    f.write("\n")
os.chmod(path, 0o600)
print("写入", path)
PY

# ── register with the speaker daemon's service hub (hermes-minitoo ≥ 0.1.9), if present ──
if curl -sf -m 3 http://127.0.0.1:8765/health >/dev/null 2>&1; then
  say "检测到音箱守护进程（127.0.0.1:8765）— 注册 ncm-web 为受管服务"
  PYBIN="$(command -v python3 || echo /usr/bin/python3)"
  if curl -s -m 10 -X POST http://127.0.0.1:8765/services/register \
      -H 'Content-Type: application/json' \
      -d "{\"name\":\"ncm-web\",\"cmd\":[\"$PYBIN\",\"$REPO/scripts/ncm-web.py\"],\"health\":\"http://127.0.0.1:$PORT/api/state\",\"port\":$PORT,\"autostart\":true,\"url\":\"http://127.0.0.1:$PORT/\",\"note\":\"网易云音乐网页端 + API\"}" >/dev/null; then
    say "已注册：开机自启与崩溃恢复由音箱守护进程接管（launchd agent 可不再需要）"
  else
    warn "注册失败——音箱守护进程可能 < 0.1.9。仍可用 ~/.ncm-web/config.json 的 service.cmd 兜底"
  fi
fi

# ── launchd agent (macOS) ──
if [ "$DO_AGENT" = 1 ]; then
  if [ "$(uname -s)" != Darwin ]; then
    warn "非 macOS：跳过 launchd。Linux 请自己写 systemd user unit，或后台跑："
    warn "  nohup python3 $REPO/scripts/ncm-web.py >> $HOME_DIR/ncm-web.log 2>&1 &"
  else
    mkdir -p "$HOME/Library/LaunchAgents"
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$(command -v python3 || echo /usr/bin/python3)</string>
    <string>$REPO/scripts/ncm-web.py</string>
  </array>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME_DIR/ncm-web.log</string>
  <key>StandardErrorPath</key><string>$HOME_DIR/ncm-web.log</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
</dict>
</plist>
EOF
    launchctl bootout "gui/$UID/$LABEL" >/dev/null 2>&1 || true
    if launchctl bootstrap "gui/$UID" "$PLIST" >/dev/null 2>&1; then
      say "已注册 launchd：$LABEL"
    else
      warn "launchctl 注册失败——可能端口已被一个手动启动的实例占用：pkill -f scripts/ncm-web.py 后重试"
      warn "或者手动：launchctl bootstrap gui/$UID $PLIST"
    fi
  fi
fi

# ── Hermes skill ──
if [ "$DO_SKILL" = 1 ]; then
  SKILL_DIR="$HOME/.hermes/skills/smart-home/music-playback"
  if [ -d "$SKILL_DIR" ]; then
    BAK="$SKILL_DIR.bak.$(date +%Y%m%d%H%M%S)"
    say "已有技能，备份到 $BAK"
    cp -R "$SKILL_DIR" "$BAK"
  fi
  mkdir -p "$(dirname "$SKILL_DIR")"
  cp -R "$REPO/skill" "$SKILL_DIR"
  say "技能已安装：$SKILL_DIR"
fi

# ── done ──
URL_HOST="$HOST"; [ "$HOST" = 0.0.0.0 ] && URL_HOST="127.0.0.1"
say "完成。下一步："
printf '  1. 打开 http://%s:%s/\n' "$URL_HOST" "$PORT"
printf '  2. 左下「后端与账号」→ 扫码登录（官方后端需先配好 API Key）\n'
printf '  3. 命令行：python3 %s/skill/scripts/ncm.py now\n' "$REPO"
[ "$HOST" = 0.0.0.0 ] && warn "绑了 0.0.0.0：局域网内任何人都能操作这个已登录账号，建议在 config.json 里设 token"
