# 整体架构与运行方式

## 1. 一句话

**单文件 Python 常驻程序**：`xscan.py` 启动多个线程，共用一份 SQLite 数据库；读取本地 config + 调用三个外部 HTTP 服务（Twitter 数据提供方、AI API、Telegram Bot API）。

```
                 config.json (不是源码提交)
                         │
       ┌─────────────────┴──────────────────┐
       │  xscan.py --run                     │
       │                                     │
  collector_loop ──► tweets (SQLite)         │
                          │                  │
                     judge_loop ──► judgments / projects
                          │                  │
                     push_loop ──► Telegram 推送
                          │
  digest_loop (每60s检查) ──► 6h / 24h 总结
                          │
  watch_loop (每60s) ──► watchlist / watch_events ──► /watchsum /watchopen /today
                          │
  bot_loop (Telegram getUpdates long polling) ──► /watch、/kw、/focus、/digest...
                          │
  main heartbeat ──► paths.heartbeat/heartbeat.json
```

外部调用：

- `TWITTER PROVIDER`：`tweetapi`（默认）/ `twexapi` / `twitterapi`，用于搜索、账号信息、余额查询
- `AI API`：默认 `https://api.deepseek.com/chat/completions`，要求能返回 OpenAI-compatible chat/completions JSON
- `Telegram Bot API`：默认 `https://api.telegram.org`，用 bot token 调 `getUpdates`/`sendMessage`

## 2. 启动和线程

`python3 xscan.py --run`（Windows `python xscan.py --run`）执行 `run_forever()`，启动 daemon threads：

| 线程 | 主要函数 | 周期/触发 |
|---|---|---|
| 采集 | `collector_loop` | 每 5 秒检查；按每条 query 的 `interval_sec` 到期才搜索 |
| 判读 | `judge_loop` | 有 pending tweets 时调用 AI 判读（批处理） |
| 推送 | `push_loop` | 每 5 秒检查待推送 |
| 3 星批量补推 | `three_star_loop` | 按 `push.three_star_batch_*` 设置 |
| 关注刷新 | `watch_loop` | 每 60 秒检查；单个账号按 `watchlist.interval_sec` 到期刷新 |
| 定时总结 | `digest_loop` | 每 60 秒检查 6h/24h 时点、周报关键词建议 |
| Bot 轮询 | `bot_loop` | Telegram `getUpdates` 长轮询 |
| 主线程 | `run_forever` | 每 5 秒更新心跳 |

进程退出由 `xscan.service`（systemd Restart=always）或 Windows 计划任务/手动 `run-windows.cmd` 管理。**没有内置看门狗脚本**；需要额外守护时由宿主服务管理器负责。

## 3. 数据流

1. **采集**：`collector_loop` 读取 `queries`（每条有 `id`、`query`、`interval_sec`、`enabled`），调用 `tw_search`，用 `query_state.last_max_id` 做 since_id 增量，把推文按 ID upsert 到 `tweets`。
2. **判读**：`judge_pending` 把未判读推文（batch_size 默认 10）交给 `deepseek_json`，解析 JSON 后写入 `judgments`；同项目归类到 `projects`（项目名/账号/CA/chain 等）；算 AI 费用写入 `budget`。
3. **推送**：`push_pending` 读达到 `push.min_stars` 的判读并发送 Telegram HTML 卡片；`pushes` 记录已推；关注中的账号有 3 星补推。
4. **总结**：`digest_once(hours=6)` / `digest24_once()` 读取窗口内 `judgments`（按 priority/opportunity/ai_stars/条数/时间排序，取前 20 个项目），附原推链接、预算、待开放区；主榜 / 待开放区 / 费用作为独立气泡发送；保存 `last_summary_*` 供 `/since`、`/last` 跳转。
5. **关注**：`/watch`/`/menu` 写入 `watchlist`；`watch_once` 用关注账号的推文搜索结果写 `watch_events`；`watch_tweet_summary` 做 `/watchsum` AI 总结；`watch_open_summary` 做 `/watchopen` / `/today` 的即时状态分类。
6. **Bot 命令**：`bot_loop` 拉 update，`handle_update` 直接调用上述函数；`/kw add`、`/focus add/del` 还会原子改写 `config.json`。
7. **配置热加载**：`collector_loop` 每轮调用 `load_cfg_file()` 读取 queries；`focus_keywords()` 进程内把 `CFG['focus_keywords']` 更新，`/kw add` 通过 `activate_keyword` 写回 config 并增/改 Q7。
8. **预算**：`budget_add` 写 `budget` 表（`x_cost_usd`、`ai_cost_usd` 都是 USD）；`deepseek_json` 自动按 token/USD 单价记账，`budget_ok` 在采集/判读/watch/自动摘要入口检查，`check_alerts` 发低余额/预算提醒（手动的临时 AI **不受** 阻止，见 FEATURES 限制）。

## 4. SQLite 表（首次启动自动建表）

| 表 | 用途 |
|---|---|
| `tweets` | 采集到的推文：id、author、text、url、first_seen、matched_terms 等 |
| `judgments` | AI 判读结果：分类、星级、机会/优先/确定性、原因、动作、tokens、created_at 等 |
| `projects` | 项目实体归并（name/handle/domain/ca/chain/stage/first_seen/last_update） |
| `signals` | 项目信号（预留） |
| `pushes` | 推送记录（tweet_id、chat/message id、时间、状态、失败重试 attempts） |
| `watchlist` | 关注列表（handle、project_name、notes、status 等） |
| `watch_events` | 关注账号的新推事件（摘要、URL、detected_at） |
| `keywords` | `/miss` 的候选词与状态（0待定/1启用/2拒绝）、source |
| `budget` | 每日 X USD / AI USD / 调用数 / 推文数 |
| `query_state` | 每条查询的 last_max_id 与最近运行状态 |
| `settings` | 运行设置（上次总结消息 id、暂停状态、等待菜单状态等） |
| `blocked_users` | 屏蔽作者 |
| `cand3_log` | 3 星补推日志 |

升级时，`ensure_schema` 对旧表做 `ALTER TABLE ... ADD COLUMN` 式迁移（如 `tags`、`priority_stars`、`certainty_stars`）。**升级前仍应备份数据库。**

## 5. 文件与路径

- 默认 Linux 路径：数据库 `/var/lib/xscan/xscan.db`，日志 `/var/log/xscan`，心跳 `/var/lib/xscan/heartbeat.json`
- 默认 Windows 路径（`config.windows.example.json`）：相对工作目录的 `data/xscan.db`、`logs`、`data`
- 配置文件：Linux `/etc/xscan/config.json`；Windows 默认脚本同目录 `config.json`。环境变量 `XSCAN_CONFIG` 可覆盖。
- 安装后 Linux 文件归 `xscan` 用户；`/etc/xscan` 允许 `xscan` 写，供 `/kw ok`、`/kw add`、`/focus add/del` 写配置。
- 模板仓库不包含任何 `config.json`、数据库、日志、watchlist、密钥。

## 6. 外部扩展点

- **AI API**：改 `deepseek.api_base`、`model`、`api_key`、`thinking`、`json_mode`。默认 DeepSeek 的 `deepseek-flash`，`thinking:"disabled"`。非 DeepSeek 若拒绝 `thinking` 就设 `""`；若不支持 JSON mode 则 `json_mode:false`。
- **Twitter API**：内置 `tweetapi` / `twexapi` / `twitterapi` 的适配在 `tw_search()`、`tw_balance()`、`tw_user_info()`。换供应商要写相应适配函数。
- **Telegram**：`telegram.api_base` 可改（例如自建 Bot API 反代）；token、chat_id、bot_username 都在配置里。
- **关键词**：`queries`，或运行时 `/kw add`（Q7 动态组）；优先词 `focus_keywords` / `/focus add|del`。
- **关注**：运行时 `/watch`，或用 SQLite `watchlist`；模板不带任何个人关注。

## 7. 限制与注意

- 单 Python 进程；同一 config/DB 不要同时跑两个 `--run`。
- 采集 `since_id` 高水位依赖提供方返回的最大 ID；搜索漏推后不会自动回补，`/miss` 只是分析并生成候选词。
- AI 判读不是事实校验；时间提取可能误读时区/相对日期，模板已对相对日期做推文时间校正，但仍要以原推为准。
- 预算不是硬上限。
- 没有内置多用户/权限系统；只处理 `telegram.chat_id`，可选 `allowed_user_ids` 进一步限定人。
- Linux 需要 `curl` 和 Python 3.10+；Windows 已在本地用 Python + curl 实测 `--check-config`/`--selftest`，Telegram 在本机需系统代理，见 `DEPLOYMENT.md`。
