# X Scan — 关键词扫 X · AI 判读 · Telegram 推送

一套可以直接部署的 **X/Twitter 机会扫描器**：

```
关键词查询 → 抓取推文 → AI 判读/评分 → Telegram 推送 → 关注列表 → 6h / 24h 总结
```

它是一个**只读研究工具**：不连接钱包、不自动交易，不要求交易所或私钥。所有密钥只放在本地 `config.json`，仓库里只有占位符。

## 文档地图

- **[功能说明](docs/FEATURES.md)** — 全部模块、评分字段、Telegram 命令、关键词/优先词、预算与限制
- **[整体架构](docs/ARCHITECTURE.md)** — 数据流、线程、SQLite 表、目录、扩展点
- **[部署与运维](docs/DEPLOYMENT.md)** — Linux systemd 和 Windows 的完整安装、升级、备份、卸载、排障
- **[AI 导入提示词](docs/AI_IMPORT.md)** — 可直接复制给其他 AI 的配置/部署提示词

## 功能

- **关键词查询**：在 `config.json` 的 `queries` 里配置自己的 X 搜索语句、抓取间隔、开关
- **AI 判读**：DeepSeek / OpenAI-compatible API；输出信息星、机会分、优先度、确定性、分类、理由、可行动作
- **Telegram**：单条高分推送、6 小时定时总结、**24 小时总结**、关注列表、/since、/last
- **关注列表**：`/watch @handle`，每个账号的新推文自动汇总；支持备注、暂停、屏蔽
- **待开放状态**：`/watchopen [小时]` 把所有关注账号分成 待开放 / 没开 / 已开 / 人物 / 无法判断；`/today` 只看今天待开放
- **预算**：记录 X API 与 AI 用量/费用，可设日/月上限；AI 与 X 费用都以 USD 估算和比较；关注总结、开放状态等临时 AI 调用也计入
- **关键词治理**：`/miss <推文>` 漏推分析、候选关键词 `/kw list|ok|no|report`
- **自检**：`--check-config`（不联网）、`--selftest`（真调用）、`--once --no-send`（真抓取/判读，不发 TG）

> 模板自带当前线上的 19 条查询（18 条启用、Q5 关闭），内容和启用状态与现用配置一致；其中 Q14–Q18 是 X Layer 抗量子专题查询，Q19–Q20 是通用发射 / 发射台关键词。若想先省 API 额度，可以先把更多查询设为 `enabled:false`，只留 1–2 条试跑。

## 快速开始

### 1. 准备

- Linux（systemd 一键安装）或 **Windows 10/11**（`run-windows.cmd` / `install-windows.ps1`；见下方和 [部署文档](docs/DEPLOYMENT.md)）
- Python **3.10+**、`curl`
- 核心只用标准库 + `curl`；推荐装 `requests` 以启用 Telegram 长连接（没有也会自动走 curl）

```bash
python3 --version
curl --version | head -n 1
```

把本目录放到服务器（或 `git clone` 你的仓库）：

```bash
cd xscan-public
cp config.example.json config.json
chmod 600 config.json
```

### 2. 填配置

编辑 `config.json`，必填的是：

| 配置 | 说明 |
|---|---|
| `provider` | Twitter API 提供方：`tweetapi`（默认）、`twexapi`、`twitterapi` |
| `tweetapi_key` / `twexapi_key` / `twitterapi_key` | 对应提供方刚刚的 key，只填当前 provider 使用的那一个 |
| `deepseek.api_key` | AI API key |
| `deepseek.api_base` | OpenAI-compatible `chat/completions` URL，默认 `https://api.deepseek.com/chat/completions` |
| `deepseek.model` | 模型名，默认 `deepseek-flash`，按你账号可用模型改 |
| `telegram.bot_token` | @BotFather 创建的 bot token |
| `telegram.chat_id` | 接收推送的 chat id（自己的数字 ID 或群组负数 ID） |
| `bot_username`（顶层） | bot 用户名，不带 @；用于「关注」按钮的 deep link |
| `allowed_user_ids`（顶层，可选） | 允许发命令的 Telegram 数字用户 id 数组；为空时允许 `chat_id` 里任何成员。**bot 在群里时强烈建议填自己的 id** |
| `queries` | **关键词**搜索数组，见下 |

其他常用项：

- `deepseek.thinking`：DeepSeek 默认 `"disabled"`。如果换的 OpenAI-compatible 端点不接受 `thinking`，设为 `""`。
- `deepseek.json_mode`：默认 `true`。如果端点不支持 `response_format: {"type":"json_object"}`，设 `false`。
- `deepseek.price_input_usd_per_million` / `price_output_usd_per_million`：用于 USD 预算估算、告警和门禁，按你的模型价格改；默认是 deepseek-flash 峰时价 0.30 / 1.20。
- `paths`：安装脚本默认使用 `/var/lib/xscan/xscan.db`、`/var/log/xscan`、`/var/lib/xscan`。
- `digest.times`：6 小时总结的发送时间（默认 `00:00 / 06:00 / 12:00 / 18:00`，北京时间）。
- `digest.daily_times`：24 小时总结的发送时间（默认 `["08:00"]`）。设成 `[]` 关闭自动 24h。
- `budget`：月/日上限（USD）；`daily_enabled` / `monthly_enabled` 控制是否启用。旧配置的 `cny_per_usd` 已不再使用。
- `watchlist.interval_sec`：关注账号刷新间隔，默认 900 秒。

#### 关键词示例

```json
{
  "queries": [
    {
      "id": "Q1",
      "name": "launch_core",
      "interval_sec": 300,
      "enabled": true,
      "query": "(\"launchpad\" OR \"fair launch\" OR \"now live\") filter:blue_verified -filter:replies -filter:retweets"
    },
    {
      "id": "Q2",
      "name": "mint_event",
      "interval_sec": 600,
      "enabled": false,
      "query": "(\"mint is live\" OR \"mint opens\" OR \"presale live\") filter:blue_verified -filter:replies -filter:retweets"
    }
  ]
}
```

- `query` 直接传给提供方的 advanced search，用 X 搜索语法；单条建议不超过 512 字符（`--check-config` 会拦）。
- `interval_sec` 至少 10 秒。套餐的 rate limit 由服务方收费/限流，模板不会替你买套餐。
- `enabled: false` 暂停该查询；先少量试跑可降低费用。
- `id` 必须唯一定位这条查询；模板内置的 19 条（Q1–Q20，无 Q7）可以删、改、替换。

**Twitter API 提供方说明**

模板内置了三个已适配的 provider：

- `tweetapi`（默认）：`api.tweetapi.com`，配置 `tweetapi_key`；`tweetapi_unit_usd` 是每次搜索估算单价，`tweetapi_low_units` 是低余额提醒阈值。
- `twexapi`：`api.twexapi.io`，配置 `twexapi_key`；默认已带 1 次/10 秒的进程级保护。
- `twitterapi`：`api.twitterapi.io`，配置 `twitterapi_key`。

**接其他 Twitter API 需要自己改** `tw_search()` / `tw_balance()` / `tw_user_info()` 三个适配函数，不是把 key 填进去就能用任意供应商。AI API 则只要兼容 OpenAI chat/completions 形态即可（`api_base`、`model`、`api_key` 可改）。

#### Telegram 怎么拿

1. 在 Telegram 找 **@BotFather**，`/newbot`，得到 `bot_token` 填进 `telegram.bot_token`。
2. 给新 bot 发 `/start`；把自己的数字用户 id 填 `chat_id`。也可以把 bot 拉进群组并设为管理员，填群的负数 id。
3. 把 bot 用户名（不带 @）填进 `bot_username`，关注按钮才会生成正确的 `t.me` 链接。
4. 模板用 **long polling (`getUpdates`)**，不需要公网 webhook，也不需要开放 80/443 入站。

> 小提醒：Telegram 的 chat id、bot token 都相当于权限凭据，别贴到公开群；第一次配置建议先私聊测试。
> 模板只处理来自 `telegram.chat_id` 的消息，其他 chat 的用户发命令会被忽略；如果在群里使用，请把 `allowed_user_ids` 设成你自己的数字用户 id，避免群成员触发付费 AI 命令。

### 3. 校验后启动

```bash
# 不联网：只检查配置结构、占位符和 queries
XSCAN_CONFIG="$PWD/config.json" python3 xscan.py --check-config

# 会调 Telegram getMe、Twitter 余额和 AI 一次；初始化 DB 并消耗少量 AI 额度；不发 TG 消息、不测搜索
XSCAN_CONFIG="$PWD/config.json" python3 xscan.py --selftest

# 运行一次采集→判读→写 DB，但不发 Telegram（仍会消耗 API 额度）
XSCAN_CONFIG="$PWD/config.json" python3 xscan.py --once --no-send
```

看到 `config ... OK` 和 selftest 的 `telegram: OK` / `twitter balance: 200` / `deepseek: 200` 后再上线。注意 selftest 只验证 token/余额/模型接口，不检查 `chat_id` 是否能收到消息，也不搜索推文；上线后发一下 `/help` 或 `/digest` 验证。

### 4. systemd 常驻（Linux，推荐）

```bash
sudo bash install.sh
sudo editor /etc/xscan/config.json   # 如果刚才没有预先填好
XSCAN_CONFIG=/etc/xscan/config.json python3 /opt/xscan/xscan.py --check-config
sudo systemctl enable --now xscan
journalctl -u xscan -f
```

`install.sh` 会：

- 创建系统用户 `xscan`（无登录 shell），文件默认不归 root 运行
- 安装代码到 `/opt/xscan/xscan.py`
- 安装配置模板到 `/etc/xscan/config.json`（已存在不覆盖）
- 创建并授权 `/var/lib/xscan`、`/var/log/xscan`
- 安装 `systemd/xscan.service` 并 `daemon-reload`
- 配置没填好时不会强行启动，会提示你先填

如果你已经在仓库根目录填好了 `config.json`，它会直接复制到 `/etc/xscan/config.json`；不会覆盖已经存在的 `/etc/xscan/config.json`。

没有 systemd 时，可以直接：

```bash
XSCAN_CONFIG="$PWD/config.json" python3 xscan.py --run
```

### 5. Windows 10/11 快速开始

Windows 也可以直接跑，模板另带 Windows 配置、前台启动脚本和登录后自动运行安装脚本：

```powershell
cd xscan-public
Copy-Item config.windows.example.json config.json
notepad config.json

python xscan.py --check-config
python xscan.py --selftest
python xscan.py --once --no-send

# 前台运行（调试）
.\run-windows.cmd

# 注册登录后后台运行（pythonw 隐藏窗口，计划任务名 XScan）
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File .\install-windows.ps1
```

Windows 用的配置模板是 **`config.windows.example.json`**（路径为相对工作目录的 `data/xscan.db`、`logs`、`data`）；不要拿 Linux 的 `config.example.json` 直接跑 Windows。Windows 默认读取 `xscan.py` 同目录的 `config.json`，无需设置 `XSCAN_CONFIG`。Telegram 直连不了的网络，先在终端设置 `HTTP_PROXY` / `HTTPS_PROXY`；计划任务的环境变量需要设在用户环境里。详见 [部署与运维](docs/DEPLOYMENT.md#2-windows-1011)。

## 常用 Telegram 命令

| 命令 | 做什么 |
|---|---|
| `/status` `/budget` | 采集状态 / 今日与本月花费 |
| `/pause` `/resume` | 暂停 / 恢复正常采集 |
| `/digest` | 立刻发一份 6h 总结（测试） |
| `/digest24` 或 `/digest 24` | 立刻发一份 **24h 总结**；默认每天 08:00 也会自动发 |
| `/since [4]` | 自上次总结以来的项目排名；加 `4` 只看信息星 4+ |
| `/last` | 跳转到上次总结 |
| `/watch @handle` | 加关注账号；`/list`、`/unwatch`、`/note`、`/editwatch` |
| `/watchsum [小时]` | 关注账号最近推文的 AI 总结（默认 24h） |
| `/watchopen [小时]` | 所有关注账号的开放状态总览 |
| `/today` | 今天（北京时间）明确待开放的项目；原推链接+原文 |
| `/miss <推文链接或ID>` | 漏推分析、生成候选关键词 |
| `/kw list` / `/kw view` | 查看启用中的采集查询、动态关键词、优先关键词、候选词统计 |
| `/kw add <词>` | **直接添加普通关键词并启用**，写入 Q7 动态查询 |
| `/kw candidates` | 查看漏推分析生成的关键词候选 |
| `/kw ok <id>` `/kw no <id>` `/kw report` | 启用/拒绝候选词；关键词命中报告 + AI 建议 |
| `/focus add <词>` `/focus del <词>` `/focus list` | **添加/删除/查看优先关键词**（例如 `ink`） |
| `/help` | 帮助 |

说明：`/watchopen` 的状态是 AI 按规则判断：**公开发射台 / mint / 公售 / TGE 已对公众开放** 才算“已开”；主网上线、投票、产品更新、只有 early access 或白名单不算。判断附原推链接；最终以项目原推为准。没有明确未来时间的不算“待开放”。 `/watchopen` 当前是用命令即时判读，不落库标签。

关键词分两种：

- **普通关键词** `/kw add ink`：会被加入 Q7 动态查询，真的参与 X 搜索和采集。
- **优先关键词** `/focus add ink`：不改变搜索；推送/总结命中时加 `🔴 INK 重点` 标记，用来突出你最在意的主题。

## 目录结构

```
xscan-public/
├── xscan.py                 # 主程序（单文件，stdlib + curl）
├── config.example.json      # Linux 配置模板（/var 路径）；无任何真实密钥
├── config.windows.example.json  # Windows 配置模板（相对 data/ logs/）
├── install.sh               # Linux/systemd 安装脚本
├── install-windows.ps1      # Windows 登录自启动计划任务安装脚本
├── run-windows.cmd          # Windows 前台启动/调试脚本
├── systemd/xscan.service
├── docs/
│   ├── FEATURES.md          # 功能说明 + 命令表
│   ├── ARCHITECTURE.md      # 整体架构/数据流/数据表
│   ├── DEPLOYMENT.md        # Linux/Windows 部署与运维
│   └── AI_IMPORT.md         # 给 AI 助手照着做的导入/配置提示词
├── tests/test_template.py   # 离线测试（配置检查、源码编译）
├── .github/workflows/check.yml
├── LICENSE                  # MIT
├── CHANGELOG.md
└── .gitignore
```

## 数据与安全

- **不要提交 `config.json`**：`.gitignore` 已忽略；示例配置只有 `PASTE_...` 占位符。
- 服务器上建议 `chmod 600 config.json`；`install.sh` 设为 `xscan:xscan` 0600，并让服务有 `/etc/xscan` 写权限，以支持 `/kw ok` 更新动态关键词。
- **预算不是全局硬上限**：采集/判读/watch 和自动摘要前会检查预算，但 `/watchopen`、`/today`、`/watchsum`、`/kw report` 等临时 AI 调用仍可能继续消费。它是费用提醒和采集门禁，不是钱包或账单的硬性上限。
- 日志、SQLite DB 在 `paths` 指定目录；DB 首次启动自动建表，无需手动导入。
- 这是研究辅助工具；AI 判读和项目时间可能错，任何资金行动前看原推并自行核对。
- 关键词搜索依赖提供方；搜索 API 可能漏推，没有任何工具能保证 100% 覆盖。模板的原推链接和 `/miss` 就是为核查准备的。
- 模板不包含原运营实例的 API key、bot token、chat id、私有关注名单或数据库。

## 本地/离线测试

```bash
python3 -m py_compile xscan.py
python3 tests/test_template.py
```

测试不会访问网络、不会调用任何 API；会验证示例配置占位符、填好后 `--check-config` 通过、源码可编译。

## 故障排查

| 现象 | 检查 |
|---|---|
| `CONFIG ERROR: missing ...` | 还有 `PASTE_...` 没填，或路径/queries 缺字段 |
| `telegram: FAIL` | token 是否有空格、bot 是否已被你 `/start` 过、chat_id 是否为数字/负数群 ID |
| `twitter balance: 403/429/503` | key 无效、套餐/余额不足或提供方限流；检查 provider 与 key 是否对应 |
| `deepseek: ...` | `api_base` 是否包含完整 `/chat/completions`；模型名；不支持 `thinking` 时设为空；不支持 JSON mode 时 `json_mode:false` |
| 长时间没新推文 | `queries` 是否启用/语法是否兼容；`interval_sec` 是否太长；提供方返回码看 journalctl |
| 总结没发 | `digest.times` / `digest.daily_times` 是北京时间；只在对应小时内前 5 分钟触发；可直接 `/digest` / `/digest24` 测试 |
| 费用估错 | AI 价格在 `deepseek.price_*_usd_per_million` 修改；X API 按提供方实际账单；预算数值只是估算 |

## 给 AI 助手的导入方式

把整个目录发给你的 AI 编码助手（或给出你的 Git 仓库链接），并让它读：

→ **[docs/AI_IMPORT.md](docs/AI_IMPORT.md)**

里面是一段可直接复制的安装/配置提示词，要求 AI 先读 README、缺哪些信息一次性来问你、绝不打印或提交密钥，然后跑离线检查、连接自检、安装服务，并报告结果。

## License

MIT。详见 [LICENSE](LICENSE)。
