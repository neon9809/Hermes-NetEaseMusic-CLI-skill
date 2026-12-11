# Changelog

## 0.2.0 — 2026-12-11

- **双后端**：官方 `@music163/ncm-cli` 与社区 `api-enhanced`，网页端「后端与账号」页一键切换（切换前自动停止播放）。
- 社区后端（新）：App 协议 + `MUSIC_U` cookie，VIP / 单曲付费曲目可播（实测红心最近 50 首 50/50、`jymaster` 母带音质）；自带 api-enhanced 服务进程管理与本地 mpv 实例（队列、`end-file` 推进、URL 惰性解析、模式、跳播）。
- 账号与登录：扫码登录（社区返回二维码图片、轮询状态）、刷新登录态、退出登录；两个后端的账号独立显示。
- 音质可选：standard / higher / exhigh / lossless / hires / jymaster。
- 队列页显示歌名/歌手/时长（社区后端可点击跳播）；灰行文案按后端区分「开放平台无授权」与「无音源」。
- 歌词按 `songId` 跟随换歌，支持一行多时间戳与翻译行。
- 控制台按后端切换：官方透传 `ncm-cli`，社区透传 api-enhanced 路由。
- 服务拆分：`ncm_web/` 包（config / mpv / official / community / server），`scripts/ncm-web.py` 仅作启动器。
- 技能 `ncm.py` 改为 ncm-web 的 HTTP 客户端（两后端命令一致），服务未跑时按 `service.cmd` 自启。

## 0.1.0 — 2026-12-11

- 首个版本：单后端（ncm-cli）+ 网页端（搜索、每日推荐、FM、红心、歌单、队列、歌词、控制台）。
- 封面按队列反查 songId 再 search（带 1 小时缓存）；播放模式经 mpv IPC。
