# Hermes-NetEaseMusic-CLI-skill

网易云音乐的本地播放器：一个网页端 UI + 一套 HTTP API + 给 Hermes Agent 用的技能，**双后端**——官方 CLI（授权稳但曲库窄）和社区开源 API（曲库同手机 App，VIP 曲目也能放）。声音交给 `mpv`，可以直接走蓝牙音箱。

![搜索页](docs/screenshots/01-search.png)

> 个人自用项目。社区后端是逆向的网易云 App 协议，仅供自己账号的本地播放，不要用于任何分发/商业用途；不提供、不收集任何账号凭据。

## 为什么有「双后端」

同样一首歌，两套接口给的答案不一样。实测《人生剩下的难题》(id 3446271874)，账号是黑胶 VIP：

| | 官方 ncm-cli | 社区 api-enhanced |
|---|---|---|
| 授权判定 | `visible: false`、`userMaxBr: 0` | `plLevel: jymaster` |
| 能拿到的音源 | 无（「暂无音源或暂无播放权限」） | FLAC 81 MB，`code: 200` |
| 红心歌单最近 50 首 | 25 可播 / 25 灰 | **50 / 50 可播** |

官方接口走的是开放平台自己的授权体系，和手机 App 不是一套；社区接口走 App 协议 + `MUSIC_U` 登录态，所以和手机上「能不能听」基本一致。代价是它逆向、非官方，网易改版或风控时可能失效——那就切回官方后端。

两个后端共用同一套 UI 和 API，切换是配置项（网页端「后端与账号」页，或 `ncm.py backend community`）。

## 功能

- 搜索播放（自动跳过不可播版本）、每日推荐、私人 FM、红心歌单、我的歌单、最近播放
- 播放控制：暂停/继续/上下首/进度拖拽/音量/列表循环·单曲循环·随机
- 队列：查看、加入、清空；社区后端支持点任意一首跳播
- 滚动歌词（按 songId 跟随换歌，含翻译行）
- 红心/取消红心、歌单创建/加歌/删歌、播放整个歌单
- 「后端与账号」页：切换后端、扫码登录、显示 VIP 状态、调音质（128k→超清母带）
- 蓝牙音箱共存：检测到 `mpv` 在播就自动让出 BLE（配合 [hermes-minitoo](https://github.com/neon9809/hermes-minitoo) 的状态屏守护进程）

## 安装

依赖：`python3 ≥ 3.9`（只用标准库）、`mpv`、`node ≥ 22` + `pnpm`（社区后端）、`ncm-cli`（官方后端）。

```bash
git clone https://github.com/neon9809/Hermes-NetEaseMusic-CLI-skill.git
cd Hermes-NetEaseMusic-CLI-skill
./install.sh
```

`install.sh` 会交互式问四件事，然后写好 `~/.ncm-web/config.json`、装依赖、注册 launchd 开机自启（macOS）：

1. **后端**：`community`（默认，曲库全）/ `official`（官方，需自备 API Key）
2. **绑定地址**：`127.0.0.1`（只有本机）/ `0.0.0.0`（局域网可访问）
3. **端口**：默认 8766
4. 是否把技能装进 `~/.hermes/skills/smart-home/music-playback`

非交互：`NCM_BACKEND=community NCM_HOST=0.0.0.0 NCM_SKILL=1 ./install.sh -y`

**音箱生态**：如果装了 [hermes-minitoo](https://github.com/neon9809/hermes-minitoo) ≥ 0.1.9（音箱状态屏守护进程），install.sh 会检测到它并把 ncm-web 注册进它的服务中枢——开机拉起、崩溃自动恢复、`minitoo.py services --start/--stop ncm-web` 都归它管，launchd agent 这步就可以省了。

### 登录

打开 `http://127.0.0.1:8766/` → 左下「后端与账号」→ **扫码登录 / 换账号**（用网易云音乐 App 扫）。两个后端的登录态互相独立：

- 社区后端：扫码拿到 `MUSIC_U` cookie，存 `~/.ncm-web/cookie.txt`（0600，**等同于账号密码**），约半年有效，可点「刷新登录态」续期
- 官方后端：先 `ncm-cli config set appId/privateKey`（[开放平台](https://developer.music.163.com/st/developer/apply/account?type=INDIVIDUAL) 申请），再扫码；二维码 5 分钟过期

## 命令行

技能自带 `skill/scripts/ncm.py`，只跟 ncm-web 说话，所以两个后端命令完全一样：

```bash
ncm.py play "很难 张震岳"          # 搜 → 选第一个可播 → 播 → 确认真的在播
ncm.py play "晴天" --artist 周杰伦  # 强制歌手
ncm.py play "晴天" --dry-run       # 只看选了什么
ncm.py search "廖俊涛" --limit 10  # 带「可播/不可播」列
ncm.py liked --limit 50 --play     # 红心最近 50 首里播第一首可播的
ncm.py now / pause / resume / stop / next / prev
ncm.py mode shuffle / volume 60 / queue --add 185706 / queue --clear
ncm.py daily / fm / lyric / account / backend
```

服务没起时 `ncm.py` 会按 config 里的 `service.cmd` 自己拉起来。

## HTTP API

`GET /api/state` · `/api/backend` · `/api/account` · `/api/search?q=&limit=` · `/api/liked?limit=` · `/api/daily?limit=` · `/api/fm?limit=` · `/api/history?limit=` · `/api/lyric?id=` · `/api/queue` · `/api/playlists/{created,collected}` · `/api/playlist?id=&limit=`
`POST /api/play` `{"id","originalId"}` · `/api/play/query` `{"q","artist"?}` · `/api/pause|resume|stop|next|prev` · `/api/seek` `{"seconds"}` · `/api/volume` `{"level"}` · `/api/mode` `{"mode"}` · `/api/queue` `{"id","next"?}` · `/api/queue/clear` · `/api/queue/jump` `{"index"}` · `/api/like|unlike` `{"id"}` · `/api/playlist/play` `{"id"}` · `/api/playlist` `{"name","privacy"?}` · `/api/playlist/add|remove` `{"playlistId","ids"}` · `/api/backend` `{"id"}` · `/api/backend/config` `{"quality"}` · `/api/login/qr` · `/api/login/refresh` · `/api/logout`
透传：`POST /api/cli` `{"args":["state"]}`（官方）· `GET /api/raw?path=/song/detail?ids=1`（社区）

绑 `0.0.0.0` 时设 `NCM_WEB_TOKEN`（或 config `token`），客户端加 `Authorization: Bearer <token>`。

## 结构

```
scripts/ncm-web.py      启动器
ncm_web/config.py       ~/.ncm-web 路径、config.json 读写
ncm_web/mpv.py          mpv IPC（命令/属性/事件、播放模式）
ncm_web/official.py     官方后端：ncm-cli 子进程
ncm_web/community.py    社区后端：api-enhanced + 自持 mpv 实例 + 队列
ncm_web/server.py       路由、后端切换、HTTP
web/index.html          单文件前端
skill/                  Hermes 技能（SKILL.md + ncm.py）
```

运行时目录 `~/.ncm-web/`：`config.json` `cookie.txt` `api-enhanced/` `queue.json` `mpv.log` `api.log` `ncm-web.log`。

## 已知限制

- **社区后端**是逆向接口，网易改版/风控会导致失效；刷新 cookie（「刷新登录态」）能解决大部分「搜得到、放不出来」。
- 社区后端的 API 服务自带 2 分钟响应缓存且 key 只含 URL，本项目每次请求带 `_t=<纳秒>` 绕开；自己写脚本调 8767 时要注意。
- 音源 URL 约 20 分钟过期：队列由本项目持有，**播到哪首才取哪首的 URL**。
- 私人 FM 一次给 3 首左右（接口行为，不是 bug）。
- 蓝牙音箱音质受 A2DP 限制；`hires`/`jymaster` 只在有线或高清编码时才有意义。
- 官方 backend 的队列只有加密 ID，没有歌名（ncm-cli 不返回）；社区后端的队列有完整信息，可跳播。

## 排错

| 现象 | 处理 |
|---|---|
| 搜得到但播放报「暂无音源」 | 社区后端：登录态失效 → 刷新/重扫；官方后端：该曲目开放平台无授权，换社区后端 |
| 页面一直「连接中…」 | `curl 127.0.0.1:8766/api/state`；服务没起就 `python3 scripts/ncm-web.py`，看 `~/.ncm-web/ncm-web.log` |
| `api-enhanced` 起不来 | `~/.ncm-web/api.log`：常见是 node < 22 或没跑 `pnpm install --prod` |
| 点了播放但停在 0:00 | mpv 的 `pause` 残留；本项目已强制复位，若复现看 `~/.ncm-web/mpv.log` |
| 局域网打不开 | 绑的是 `127.0.0.1`；改 config `host` 为 `0.0.0.0` 并重启（建议同时设 token） |
| 音箱没声音 | `mpv --audio-device=help` 查设备名，写进 `~/.config/mpv/mpv.conf` |

## License

MIT。第三方组件：`@music163/ncm-cli`（网易，MIT）、[api-enhanced](https://github.com/NeteaseCloudMusicApiEnhanced/api-enhanced)、`mpv`。
