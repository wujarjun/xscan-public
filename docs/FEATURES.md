# 功能说明

X Scan 是一个自部署的 **X/Twitter 公开信息扫描器**：按关键词抓推文，用 AI 给项目和推文判读打分，再通过 Telegram 推送、总结和关注更新。它**只读信息，不连接任何钱包，不执行买卖、转账或授权**。

## 总览

| 模块 | 做什么 |
|---|---|
| 关键词采集 | 按 `config.json` 的 `queries` 定时搜索 X，去重后写入 SQLite |
| AI 判读 | 对每条推文输出是否相关、分类、信息星、机会分、优先度、确定性、理由、可执行动作和截止时间 |
| 即时推送 | 高分项目发 Telegram；支持关注账号的 3 星补推、批量合推、关注按钮 |
| 6h 总结 | 默认 00/06/12/18 点，按「优先度→机会→信息星→数量→最新」取前 20 个项目 |
| 24h 总结 | 默认每天 08:00，最近 24 小时窗口，同样取前 20；手动 `/digest24` |
| 关注列表 | `/watch @handle`；关注账号新推文进入 `/watchsum` 总结 |
| 开放状态 | `/watchopen` 把所有关注账号标为：待开放 / 没开未公布时间 / 已开或已结束 / 人物（不是项目）/ 无法判断 |
| 今日待开放 | `/today` 只列今天（北京时间）明确给出开放时间的已关注项目，带原推 URL 与原文 |
| 漏推分析 | `/miss <推文链接或ID>` 让 AI 反推漏抓关键词，进入候选词列表 |
| 关键词管理 | `/kw list|view` 查看、`/kw add` 直接添加并启用普通关键词；候选词启用/拒绝；周报 |
| 优先关键词 | `/focus add|del|list` 增删查 `focus_keywords`；命中时只加重点标记，不改变搜索 |
| 预算 | 记录 X API 与 AI 估算费用，支持日/月上限、提醒和采集门禁 |

## 1. 关键词采集

`queries` 是一个数组，每项包含：

```json
{
  "id": "Q1",
  "name": "launch_core",
  "interval_sec": 300,
  "enabled": true,
  "query": "(...关键词...) filter:blue_verified -filter:replies -filter:retweets"
}
```

- `query` 会传给所配置的 Twitter 提供方，语法是 X advanced search。
- `interval_sec` 是每条查询的目标轮询间隔，最小 10 秒（`--check-config` 会校验）。
- `enabled: false` 只是暂停该查询，不改关键词。
- 示例配置带当前线上 19 条查询（18 条启用、Q5 关闭）；Q14–Q18 覆盖 X Layer 抗量子新闻、抗量子发射台、ML-DSA/SLH-DSA 验证栈、已见项目和 OKX 抗量子身份 SBT；Q19–Q20 是通用发射动作 / launch 预告关键词，想节省额度时可先关掉一些，只留 1–2 条。
- 用 `/kw add 词` 添加的是 **Q7 动态关键词组**，会自动写进 `config.json` 的 `dynamic_phrases` 并重建 Q7；默认过滤 `blue_verified`，不含回复/转推。
- 每条查询按自己的 `interval_sec` 调度；`collector_loop` 每轮读取配置文件，新加/改的关键词无需重启采集循环。

每次搜索的结果会按推文 ID 去重写入 `tweets`，并记录 `matched_terms` 是哪个查询命中的。搜索 API 依赖第三方提供方，**可能漏推；模板做不到保证 100% 覆盖**，所以另外提供 `/miss`。

## 2. AI 判读与评分

批量把推文交给 AI（默认 DeepSeek 的 OpenAI-compatible chat/completions 接口），每项重要输出：

| 字段 | 含义 |
|---|---|
| `relevant` / `category` | 是否相关；`new_project` 新项目、`token_launch` 发币、`kol_launch` 账号发币、`project_update` 项目更新、`alpha`、`noise` |
| `ai_stars` / `stars` | 信息价值 1–5 星 |
| `opportunity_stars` | 机会分 0–5 |
| `priority_stars` | 优先度 0–10；Telegram 卡片显示等级：9–10 S，7–8 A，5–6 B，3–4 C，0–2 D |
| `certainty_stars` | 确定性 0–5；无背景/粉丝少只降低确定性，不直接压低优先度 |
| `reason` | 一句话中文理由 |
| `action` / `action_deadline` | 建议的可做动作及截止时间（AI 提取，需以原推为准） |
| `project_name` / `project_handle` / `ca` / `chain` | 识别到的项目实体 |
| `tags` / `red_flags` | 机制、官方、背书等标签；风险项 |

判读结果写入 `judgments`，并更新 `projects`。评分是 AI 研究意见，不是投资建议，也不是保证准确的数据库。

## 3. Telegram 命令

### 基础

| 命令 | 说明 |
|---|---|
| `/help` | 帮助 |
| `/status` | 采集状态（各查询近期运行） |
| `/budget` | 今日/本月 X API 与 AI 估算费用 |
| `/pause` `/resume` | 暂停/恢复采集、判读、推送 |
| `/digest` | 立刻发一份 6h 总结（测试） |
| `/digest24` 或 `/digest 24` | 立刻发一份 24h 总结 |
| `/since [4]` | 从上次总结以来按项目去重排名；带 `4` 只看信息星 4+ |
| `/last` | 上次总结的跳转 |

### 关注

| 命令 | 说明 |
|---|---|
| `/watch @handle` | 直接添加关注（只关注 X 推文；不做官网变更通知） |
| `/watch 0xCA` | 按合约添加关注 |
| `/menu` | 按钮式关注管理（添加、暂停、删除） |
| `/list [all|paused]` | 查看关注 |
| `/unwatch <handle|CA|id>` | 暂停关注 |
| `/delwatch <handle|CA|id>` | 删除关注 |
| `/note <handle|CA|id> [内容]` | 设置/查看备注；`-` 清空 |
| `/editwatch <旧handle|id> <新@handle>` | 手动改推特账号 |
| `/watchupd` | 立刻刷新关注列表并汇总 |
| `/watchsum [小时]` | 关注账号最近推文的 AI 总结（默认 24h） |
| `/watchopen [小时]` | 所有关注账号的开放状态总览（默认 72h） |
| `/today` | 今天（北京时间）明确待开放的项目 |

`/watchopen` 分类口径：

- **待开放**：原文明确给出未来 open/mint/TGE 等时间，并有北京时间 + 原文时间原话 + 原推 URL
- **没开·未公布时间**：还没开但没说时间，或只有 soon；只看到主网/产品更新/投票/early access 也算未公布
- **已开/已结束**：公开发售/mint/TGE/发射台已对公众开放
- **人物（不是项目）**：创始人、艺术家、KOL 的个人号
- **无法判断**：信息不足

> `/watchopen` 是调用命令时即时 AI 判读，不落库标签；`/watchopen`、`/today` 中所有 `原推文` / `来源推文` 都直接显示原始 `https://x.com/...` URL，不用蓝色锚文字。
> 时间以原推为准；AI 可能判错，重要事件点原推核实。

`/watchopen` 会先发一张「状态 / 项目 / 时间」总览表（待开放 / 没开 / 已开 / 人物 / 未知），再按状态分组发明细；总览表下面每个账号有「❌ 取消关注」按钮（真正删除关注项）。`/menu` 显示加粗项目名，下一行是 x.com 链接，用户名右侧也有行内取消关注链接；底部保留暂停、删除、备注、改推特按钮。

### 关键词

| 命令 | 说明 |
|---|---|
| `/kw list` / `/kw view` | 查看当前 **采集查询**、**Q7 动态关键词**、**优先关键词**、候选词统计 |
| `/kw add <词或"短语">` | 直接添加**普通关键词**并启用，写入 Q7 动态查询 |
| `/kw candidates` | 查看 `/miss` 产生的候选关键词 |
| `/kw ok <id>` | 启用候选词 |
| `/kw no <id>` | 拒绝候选词 |
| `/kw report` | 关键词命中统计 + AI 优化建议 |
| `/miss <推文链接或ID>` | 漏推分析，生成候选关键词 |
| `/focus list` | 查看优先关键词 |
| `/focus add <词>` | 添加优先关键词，如 `/focus add ink` |
| `/focus del <词>` | 删除优先关键词（大小写不敏感） |

**普通关键词 vs 优先关键词**

- 普通关键词：进入 Q7 搜索查询，会实际抓取。
- 优先关键词：不改变搜索；在推送/总结里命中项目名、账号、链或推文文本时加 `🔴 INK 重点` 标记。用于提醒自己关注的主题。

内置示例查询的 `focus_keywords` 为空；新用户不会继承老用户的关注名单或优先词。

### 屏蔽

`/block @handle`、`/unblock @handle`、`/blocked`：屏蔽/解除/查看，被屏蔽作者不进入推送和总结。

## 4. 推送与总结

- 单条推送门槛由 `push.min_stars` 控制（默认 4）；关注账号的补充规则和 3 星批量合推由 `push.*` 开关配置。
- 6h 总结：`digest.times`，默认 00:00/06:00/12:00/18:00（北京时间代码内固定用 `BJ`）。
- 24h 总结：`digest.daily_times`，默认 `["08:00"]`；设 `[]` 关闭自动，仍可 `/digest24` 手动发。
- 总结按项目聚合：先按优先度、机会分、信息星、条数、时间排序，取前 20 个项目；附原推链接、AI 理由、机会/确定性/可做/截止，再附待开放区和预算。主榜、待开放区、费用各用独立气泡发送（超长再自动拆）。
- 24h 总结和 6h 总结共用同一个 `last_summary_message_id`，`/since` 从最近一次总结的时间开始；发 24h 总结后也会把「上次总结」推进到它发送的时间。

## 5. 预算

- `budget.enabled`、`daily_enabled` / `monthly_enabled`、`daily_usd`、`monthly_usd`、`alert_ratio`。
- **X API 费用与 AI 费用都以 USD 记**（AI 读取 `deepseek.price_input_usd_per_million` / `price_output_usd_per_million`，默认按 deepseek-flash 峰时价 0.30 / 1.20 估算）。
- 所有 DeepSeek 调用都计入预算，包括判读、关注总结、`/watchopen`、价格分析等；失败重试的 token 也计费。
- 预算检查是采集/判读/watch/自动摘要前的门禁和提醒，**不是全局硬上限**：`/watchopen`、`/today`、`/watchsum`、`/kw report` 等手动临时 AI 调用仍可能继续消费。
- 历史列名 `budget.ai_cost_usd` 里的值也是 USD；旧配置 `budget.cny_per_usd` 已不再使用。

## 6. 数据存储与清理

- SQLite 路径：`paths.db`；日志目录 `paths.log`；心跳 `paths.heartbeat/heartbeat.json`。
- 拆库方式：删除 `xscan.db` 等于清空推文/判读/关注/关键词/预算状态；先停服务并备份。
- `settings` 表保存上次总结、暂停等运行状态；`query_state` 保存每条查询的 `since_id` 高水位。
- `/kw add` 和 `/focus add/del` 会改写配置文件；其他命令主要写 SQLite。

## 7. 已知限制

- Twitter 提供方只内置 `tweetapi` / `twexapi` / `twitterapi`；接别的供应商要改 `tw_search` / `tw_balance` / `tw_user_info`。
- X 搜索是第三方的，可能漏推、限流或计费口径变化；`/miss` 只能事后分析，不能保证补回。
- AI 判读/时间提取可能出错；`/watchopen` 的判断有来源链接，最终以原推为准。
- 预算为估算；不是强制消费上限。
- 单条查询单轮分页有 20 页上限（关注账号 5 页）；正常量级未触发，但极端持续超限时需要手工处理或后续实现 cursor 续页。
- 模板是单进程、单 Telegram chat 设计；多实例请用独立目录、DB 和 bot。
- Windows 版需要 Python 3.10+；国内网络访问 Telegram 常需系统代理，见部署文档。
