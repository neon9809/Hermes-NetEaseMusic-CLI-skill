---
name: music-playback
description: Use when 放歌/搜歌/控制播放/歌词/播放模式，或用改 ncm-web 网页端。
version: 0.2.1
author: neon9809
license: MIT
platforms: [macos, linux]
metadata:
  hermes:
    tags: [music, playback, ncm-cli, api-enhanced, mpv, bluetooth, speaker]
    related_skills: [divoom-minitoo]
---

# 放歌 / 播放控制

## When to Use

- 用户想放歌、搜歌、推荐歌、看歌词，或控制正在播的音乐（暂停/继续/上下首/音量/播放模式/队列）
- 用户想把音乐放到蓝牙音箱上（先看「往蓝牙音箱放音」）
- 用户要改网页端 / ncm-web 的接口与界面
- Don't use for：转码/剪辑本机音频（ffmpeg）、给视频配乐、生成音乐

## 架构：一个入口，两个后端

**所有点歌都走 `ncm-web`**（本地 HTTP 服务，端口 8766），它内部再选一个后端：

| | 官方 ncm-cli（`official`） | 社区 api-enhanced（`community`，默认） |
|---|---|---|
| 协议 | 网易云开放平台 API | 逆向的 App 协议（eapi/weapi + `MUSIC_U` cookie） |
| 曲库 | 只有开放平台授权范围内的曲目；**VIP 专属、单曲付费曲目返回 `visible:false`**，会员也放不了 | 与手机 App 一致；VIP / 单曲付费曲目能拿完整音源（实测 `jymaster` 母带级） |
| 登录 | 开发者 AppId + privateKey，再扫码 | 只需扫码拿 cookie（有效期约半年） |
| 稳定性 | 官方接口，稳 | 逆向接口，网易改版/风控可能随时失效 |
| 依赖 | `@music163/ncm-cli` + mpv | `api-enhanced`（Node ≥22）+ mpv |

判定口诀：**用户抱怨「手机上能听，这儿放不出来」→ 切社区后端。** 反过来，社区后端哪天被风控打死，就切回官方。

```bash
ncm.py backend              # 看当前后端 + 两个后端的登录态
ncm.py backend community    # 切（会先停止当前播放）
ncm.py account              # 两个后端各自的账号
```

## 前置：服务在不在

```bash
ncm.py now                  # 一条命令同时检查服务和播放状态
```

服务没起时 `ncm.py` 会按 `~/.ncm-web/config.json` 的 `service.cmd` 自己拉起（install.sh 会写这一项）；起不来就 `python3 <repo>/scripts/ncm-web.py`（或 launchd 的 `ncm-web` agent）。**不要自己拼 curl 去 Play，先跑 `ncm.py`。**

本机的 ncm-web 已写入音箱守护进程的服务注册表（`~/.hermes/minitoo-services.json`）：守护进程升级到 0.1.9+ 并重启后，开机拉起/崩溃恢复/`minitoo.py services --start|--stop ncm-web` 即由它接管（接口见 divoom-minitoo 技能的 `references/service-hub.md`）。

## 点歌：一律用 ncm.py

```bash
ncm.py play "很难 张震岳"            # 搜→选第一个可播→播→确认真的在播
ncm.py play "晴天" --artist 周杰伦    # 强制歌手；--index N 选第 N 个可播版本
ncm.py play "晴天" --dry-run         # 只看选中什么，不播
ncm.py search "廖俊涛" --limit 10    # 带 可播/不可播 列的搜索结果
ncm.py liked --limit 50 [--play]     # 红心最近 N 首哪些能播；--play 播第一首可播
ncm.py daily / fm [--limit N] [--play]
ncm.py now / pause / resume / stop / next / prev
ncm.py mode list|one|shuffle        # 不带参数=查看
ncm.py volume 60                    # 不带参数=查看
ncm.py queue [--add ID] [--next] [--clear]
ncm.py lyric [--id ID]              # 时间轴歌词
```

退出码：0 成功 · 1 没有可播版本 · 2 起播失败 · 3 服务/ncm-cli 缺失 · 4 接口报错。
脚本是纯标准库，系统 python3（≥3.9）即可。

## 后端 A：社区 api-enhanced（默认）

- 代码在 `~/.ncm-web/api-enhanced`（install.sh clone + `pnpm install --prod`）；ncm-web 需要时会**自动 spawn** `node app.js`（只绑 127.0.0.1:8767），不用单独起。
- 登录态是 `~/.ncm-web/cookie.txt`（`MUSIC_U`，**0600，等价于账号密码**）：扫码流程是 `POST /api/login/qr` → 前端出二维码 → 轮询 `/api/login/status?key=` 到 `803` 落盘。网页端「后端与账号」页有按钮；也可以直接问用户扫码。
- `POST /api/login/refresh` 会把 cookie 续期（建议每次登录后隔几天点一次；失效表现为搜到的歌 `playable` 但播放报「暂无音源」→ 先 `ncm.py account`）。`POST /api/logout` 删 cookie。
- 音质默认 `exhigh`（320k）。要改：网页端「后端与账号」或 `/api/backend/config {"quality":"hires"}`。蓝牙传输本身有损，320k 够用，无损只在有线/高清编码下有意义。

## 后端 B：官方 ncm-cli

只需要在「社区后端装不起来 / 被风控」时才用，先跟用户讲清**它放不了 VIP 与单曲付费曲目**。

API Key 是硬门槛：`appId` + `privateKey` 未设置时，ncm-cli **每条命令（含 `--help`）都报「API key 未设置」**。Key 只能用户本人在开放平台申请（https://developer.music.163.com/st/developer/apply/account?type=INDIVIDUAL ），**不要替用户申请，也不要把 Key 写进任何交付物**。

```bash
ncm-cli config set appId <id> && ncm-cli config set privateKey <key>
ncm-cli config set player mpv
ncm-cli login --background           # 二维码 5 分钟过期
```

## 往蓝牙音箱放音（关键风险）

音箱是 Divoom MiniToo 时，先 `skill_view(name='divoom-minitoo', file_path='references/status-display.md')` 读「外部播放器共存」一节。要点：

- 固件 2.4.0：A2DP 出声时 BLE 中央仍连着 → 音箱 BLE 串口挂死，只能断电重启。**不要 `launchctl bootout` 守护进程**——0.1.8 起它自带 music hold：`pgrep -x mpv` 检测到播放器就自动释放 BLE，放完等 15 s 恢复，提示音照常叠在音乐上出。
- 两个后端都靠 mpv 出声，hold 对两者都生效（ncm-cli 自己 spawn 的 mpv 和社区后端的 mpv 都叫 `mpv`）。
- 声音去哪由 `~/.config/mpv/mpv.conf` 的 `audio-device=coreaudio/<MAC>:output` 决定（ncm-cli 与 api-enhanced 都没有选设备参数）；改了它所有 mpv 播放都走那台设备。设备名用 `mpv --audio-device=help` 查。

## 网页端 ncm-web

`scripts/ncm-web.py` 是启动器，实现在 `ncm_web/` 包（`config / mpv / official / community / server`）。`web/index.html` 是单文件前端。

```bash
python3 scripts/ncm-web.py                 # 读 ~/.ncm-web/config.json（默认 127.0.0.1:8766）
python3 scripts/ncm-web.py --host 0.0.0.0  # 暴露到局域网
```

- 独立端口独立进程，不挂在 Hermes 网关（9120）/dashboard（9119）上；Hermes 关了它照样能用。
- 局域网访问 = 把已登录账号的操作权交出去。绑 0.0.0.0 时必须配 `NCM_WEB_TOKEN`（Bearer），除非用户明确说内网可信。
- 页面：搜索 / 每日推荐 / 私人 FM / 红心歌单 / 我的歌单 / 最近播放 / 播放队列（社区后端可点击跳播）/ 歌词（按 songId 跟随换歌）/ 控制台 / **后端与账号**（切换后端、扫码登录、音质）。
- API 面（两后端同构）：`state / backend / account / login/{qr,status,refresh} / logout / search / play / play/query / pause / resume / stop / next / prev / seek / volume / mode / queue(+add|clear|jump) / liked / daily / fm / lyric / like / unlike / playlists/{created,collected} / playlist(+play|create|add|remove) / history`，外加 `cli`（官方透传 ncm-cli）与 `raw?path=`（社区透传 api-enhanced 路由）。

## Pitfalls

**通用**

- 判断「在播」只看 `state.status == playing` + `title`，**不要信 play 接口的返回值**（两个后端都已内建「起播后轮询确认」）。
- `playable` 的两套判定不一样：官方看 `visible`（授权），社区看 privilege 的 `plLevel != none`（有没有音源）。灰掉的歌不要入队，试了就是白报错。
- 歌词/封面都按 **songId** 走，不要用标题反查（同名歌会带偏）。
- **播放中途出错不再自己续播（0.2.1）**：mpv `end-file` 报错时先查 `audio-device` 是否还在 mpv 的 `audio-device-list` 里——不在 = 输出设备消失（蓝牙音箱断开/重启）→ 停播并写 `state.error`（「音频输出设备不可用（音箱断开或重启）——已停止，不会自动重播」），队列保留、不重试；设备还在的其他错误：队列 >1 首才跳到下一首，单曲队列也停播报错。`state.error` 非空时网页端顶栏红字 + toast 一次、`ncm.py now` 打印 `! …`；用户点播放（`/api/resume`）会用新 URL 重新起播当前这首。

**社区后端**

- api-enhanced 自带 **2 分钟响应缓存，key 只含 URL 不含 cookie** → 匿名和登录态会撞缓存、扫码状态轮询会被缓存住。我们的 `api()` 每次带 `_t=<纳秒>` 绕开；**自己写脚本调 8767 时也要带唯一参数**。
- 播放队列在 ncm-web 里（`~/.ncm-web/queue.json`），不在 mpv：音源 URL 约 20 分钟过期，所以是「播到哪首才去取哪首的 URL」。mpv 只放当前这一首，`loop-file` 由单曲循环控制，列表/随机由 ncm-web 的 `end-file` 事件驱动。
- mpv 的 `pause` 状态会跨文件保留：`loadfile` 前必须显式 `set pause false`，否则「点了播放但停在 0:00」。
- 起播超时/缺音源看 `~/.ncm-web/mpv.log`；API 侧看 `~/.ncm-web/api.log`；服务本身看 `~/.ncm-web/ncm-web.log`。
- 启动时若看到 `Error: xeapi public key is missing`，那是可选新协议缺密钥，**不影响**我们用的路由，忽略。
- `pnpm install --prod` 才是运行依赖；目录整个搬走会保留相对 symlink，但换机器要重装。

**官方后端**

- 包名 `@music163/ncm-cli`（带 scope）；npm 上另有同名 `ncm-cli` 的第三方仿写，别装错。`dist/index.js` 是混淆打包，**别读源码推断行为**，用 `ncm-cli commands` / `--help`。
- `state` 不返回封面和歌曲 ID：songId 从 `ncm-cli queue` 当前行 `label` 正则抓 32 位 hex，封面再按标题 search（带 1 小时缓存，别跟着 2 s 轮询打接口）。
- 播放模式只能走 mpv IPC（`~/.config/ncm-cli/mpv.sock` 的 `loop-file` / `loop-playlist` / `shuffle`）；mpv 没起来时 socket 不存在，模式要等下次起来再应用。
- `visible: true` 也不代表能播：实测 `play` 返回成功但服务端没给音源（`app.log` 里 `获取失败 … 暂无音源或暂无播放权限` → `已跳过`）。
- 凭据落在 `~/.config/ncm-cli/credentials.enc.json`、`tokens.enc.json`。**不要把 privateKey 写进任何交付物、skill 或日志。**
- 歌单播放要同时给 `--encrypted-id` 和 `--original-id`；私人 FM 必须带 `--type`/`--code`（任意值都当默认场景）。
