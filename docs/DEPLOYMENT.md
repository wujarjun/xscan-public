# 部署与运维（Linux / Windows）

本文从零开始：拿到源码 → 配好三个凭据 → 自检 → 常驻 → 验证 Telegram。

## 0. 先准备三样东西

| 凭据 | 在哪拿 |
|---|---|
| Twitter API key | 选用内置 provider 之一：`tweetapi`（默认，`tweetapi_key`）、`twexapi`（`twexapi_key`）、`twitterapi`（`twitterapi_key`）。请确保套餐有搜索额度和余额。 |
| AI API key | 默认 DeepSeek：`https://api.deepseek.com/chat/completions`，模型默认 `deepseek-flash`。也支持 OpenAI-compatible 的 `chat/completions` 端点，填 `api_base`/`model`/`api_key` 即可，见下面的“其他 AI”。 |
| Telegram bot | 在 Telegram 找 **@BotFather** → `/newbot` → 记下 token；给新 bot 发 `/start`；自己的数字 user id 作为个人 `chat_id`，群用负数群 ID；bot 用户名（不带 @）填 `bot_username`。 |

> 不要把 key、token、chat id 发到公开群或提交到 Git。`config.json` 已在 `.gitignore`。

## 1. Linux（systemd，推荐）

需要：Linux、Python 3.10+、`curl`、systemd。不需要任何第三方 Python 包。

```bash
# 1) 拿到代码（将 URL 换成你的仓库）
git clone <你的仓库URL> xscan-public
cd xscan-public

# 2) 配置（二选一）
#    a) 先本地填好，install.sh 会复制它到 /etc/xscan/config.json
cp config.example.json config.json
chmod 600 config.json
#    编辑 config.json：填 twitter key、deepseek key、telegram token/chat_id/bot_username
#    19 条当前查询都在（示例 18 条启用、Q5 关闭）；想先省额度可只留 1–2 条 enabled=true

# 3) 离线/接口校验（会消耗少量 API 额度）
python3 xscan.py --check-config                # 用 XSCAN_CONFIG 可指定别的路径
XSCAN_CONFIG="$PWD/config.json" python3 xscan.py --selftest
XSCAN_CONFIG="$PWD/config.json" python3 xscan.py --once --no-send

# 4) 安装并在后台启动
sudo bash install.sh
sudo systemctl is-active xscan
journalctl -u xscan -n 30 --no-pager

# 5) 在 Telegram 给 bot 发 /help、/status、/digest 测试
```

`install.sh` 做的事：

1. 创建无登录 shell 的系统用户 `xscan`。
2. 把 `xscan.py` 安装到 `/opt/xscan/xscan.py`。
3. 如果仓库根目录有 `config.json`，复制到 `/etc/xscan/config.json`；否则复制 `config.example.json`。**不会覆盖已有的 `/etc/xscan/config.json`。**
4. 把 `/etc/xscan`、`/var/lib/xscan`、`/var/log/xscan` 交给 `xscan` 用户并设权限（配置 0600，支持 `/kw add`、`/focus add/del` 原子改写）。
5. 安装 `/etc/systemd/system/xscan.service`（`Restart=always`、`ProtectSystem=full`，并额外允许写 `/etc/xscan`、`/var/lib/xscan`、`/var/log/xscan`），`enable --now`。

如果安装时没有填配置，脚本只安装并提示你，不会启动：

```bash
sudo nano /etc/xscan/config.json
XSCAN_CONFIG=/etc/xscan/config.json python3 /opt/xscan/xscan.py --check-config
sudo systemctl enable --now xscan
```

### 日志、启停、备份、升级、卸载

```bash
# 日志与心跳
journalctl -u xscan -f
cat /var/lib/xscan/heartbeat.json

# 启停/重启（改了 /etc/xscan/config.json 后推荐重启）
sudo systemctl restart xscan
sudo systemctl stop xscan
sudo systemctl status xscan --no-pager

# 备份（先停服务，一并备份 WAL/SHM）
sudo systemctl stop xscan
sudo cp -a /etc/xscan/config.json "/root/xscan-config-$(date +%F).json"
sudo cp -a /var/lib/xscan/xscan.db* "/root/"
sudo systemctl start xscan

# 升级代码（保留配置和 DB；不要覆盖 /etc/xscan/config.json）
cd /path/to/xscan-public && git pull
sudo bash install.sh
sudo systemctl restart xscan

# 卸载（先停服务，再决定是否保留配置/DB）
sudo systemctl disable --now xscan
sudo rm -f /etc/systemd/system/xscan.service
sudo systemctl daemon-reload
# 可选：sudo rm -rf /opt/xscan /etc/xscan /var/lib/xscan /var/log/xscan
# 可选：sudo userdel xscan
```

> `install.sh` 不覆盖已有 `/etc/xscan/config.json`；升级后用 `--check-config` 确认新字段/旧值。

## 2. Windows 10/11

需要：

- Python 3.10+（安装时勾选 **Add python.exe to PATH**）
- `curl.exe`（Windows 10/11 自带）
- 若所在网络直连不了 Telegram：先配置系统/终端代理，见本节末尾
- 不需要管理员权限即可前台运行；要注册登录启动计划任务，建议 PowerShell 用普通用户/管理员权限按系统策略运行

### 2.1 配置

```powershell
cd <解压/克隆后的 xscan-public 目录>
Copy-Item config.windows.example.json config.json
notepad config.json
```

**Windows 必须使用 `config.windows.example.json` 作为模板**：它的 `paths` 是相对工作目录的 `data/xscan.db`、`logs`、`data`。不要拿 Linux 的 `config.example.json` 直接用于 Windows（里面是 `/var/lib/...`）。

填好：

- `tweetapi_key` 或你选的 provider 对应 key
- `deepseek.api_key`、`deepseek.model`（默认 `deepseek-flash`）
- `telegram.bot_token`、`telegram.chat_id`、顶层 `bot_username`
- 可选：顶层 `allowed_user_ids`（bot 在群里时建议填自己的 Telegram 数字 ID）
- 关键词 `queries`（19 条当前查询；示例 18 条启用、Q5 关闭；Q14–Q18 是 X Layer 抗量子专题，Q19–Q20 是通用发射关键词；可按需关闭更多）

### 2.2 自检和前台运行

```powershell
python -m py_compile xscan.py
python xscan.py --check-config
python xscan.py --selftest
python xscan.py --once --no-send
python xscan.py --run
```

Windows 上默认读取 **脚本同目录的 `config.json`**；不需要设置 `XSCAN_CONFIG`（也可以用 `$env:XSCAN_CONFIG = "C:\path\config.json"` 指定其他文件）。

前台运行会占用当前 PowerShell/终端；`Ctrl+C` 停止。也可以直接双击（或 CMD 中运行）：

```bat
run-windows.cmd
```

`run-windows.cmd` 会优先用 `python`，没找到就试 Windows Python 启动器 `py -3`，并设置 `XSCAN_CONFIG`。它也接受参数，例如 `run-windows.cmd --check-config`。

### 2.3 登录后自动后台运行

```powershell
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File .\install-windows.ps1
```

脚本会：

1. 没有 `config.json` 时从 `config.windows.example.json` 复制一份，并提示先填（首次会退出，不启动）。
2. 找 Python、检查版本、对 `config.json` 跑 `--check-config`；配置没通过不会注册任务。
3. 找到同目录的 `pythonw.exe`（找不到则退回 `python.exe`，此时可能看到控制台窗口）。
4. 注册名为 `XScan` 的 **登录时计划任务**，使用 `pythonw.exe` 启动 `xscan.py --run`（不带 cmd/powershell 窗口），并立即启动。
5. 仅用 `-SkipTask` 可只做检查、不注册计划任务：

```powershell
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File .\install-windows.ps1 -SkipTask
```

管理：

```powershell
Get-ScheduledTask -TaskName XScan
Start-ScheduledTask -TaskName XScan
Stop-ScheduledTask -TaskName XScan
Get-Content .\logs\xscan.log -Tail 30 -Wait
# 移除自启动（不会删文件/配置）
Unregister-ScheduledTask -TaskName XScan -Confirm:$false
```

注意事项：

- 计划任务触发生效需要你在下次登录/已登录时；它绑定当前用户名。
- **移动文件夹后要重新运行 `install-windows.ps1`**，因为任务里是绝对路径。
- 日志文件在 `logs\xscan.log`；心跳 `data\heartbeat.json`。
- 只运行一个实例；不要同时跑 `run-windows.cmd` 和计划任务。

### 2.4 Windows 代理/Telegram 连不上

Telegram 在中国大陆网络通常需要代理。可在启动前设置当前终端环境变量：

```powershell
$env:HTTP_PROXY = "http://127.0.0.1:7897"
$env:HTTPS_PROXY = "http://127.0.0.1:7897"
$env:http_proxy = "http://127.0.0.1:7897"
$env:https_proxy = "http://127.0.0.1:7897"
python xscan.py --selftest
```

端口以你代理软件为准（常见 7890/7897/15236）。**计划任务不会继承只设在当前 PowerShell 的环境变量**：要让后台任务也走代理，在用户环境变量里设置后重新登录，或用运行脚本的宿主管环境（例如把代理写进计划任务环境）。本机测试中：直连 Telegram 返回空失败，通过本地代理后 `--selftest` 的 Telegram/Twitter/DeepSeek 均 OK。

### 2.5 Windows 卸载

```powershell
Stop-ScheduledTask -TaskName XScan -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName XScan -Confirm:$false -ErrorAction SilentlyContinue
Remove-Item .\config.json  # 如果你确认不再保留密钥；也可以先备份
# 然后删除 xscan-public 目录
```

## 3. 其他 AI（非 DeepSeek）

在 `config.json` 的 `deepseek` 对象：

```json
{
  "api_key": "你的key",
  "api_base": "https://你的AI服务/v1/chat/completions",
  "model": "你的模型名",
  "thinking": "",
  "json_mode": true,
  "price_input_usd_per_million": 0,
  "price_output_usd_per_million": 0
}
```

- 必须兼容 OpenAI 的 `chat/completions`，返回 `choices[0].message.content` 为 JSON 文本（或 `json_mode:false` 时也能解析 JSON）。
- 支持 `response_format` 就保留 `json_mode:true`；否则设 `false`。
- DeepSeek 默认使用 `thinking:"disabled"`；其他接口若拒绝 `thinking`，设为空字符串。
- 价格字段只用于本地预算估算；用别的模型请按美元每百万 token 填，或者填 0 表示不估算。默认是 deepseek-flash 的 USD 峰值价 0.30 / 1.20。

## 4. 常见问题

| 现象 | 怎么办 |
|---|---|
| `config ... FAILED` / `CONFIG ERROR` | 还有 `PASTE_...` 没填、路径/queries 校验失败，按输出字段修 `config.json` |
| Telegram `getMe` OK 但收不到消息 | 你是否给 bot 发过 `/start`？个人 chat_id 是否为数字？群是否把 bot 加进去？`--selftest` 只调 getMe，不向 `chat_id` 发消息；启动后试 `/help` |
| Telegram FAIL 无内容 | 先在终端试到 `api.telegram.org` 的代理；Windows 用 2.4 的环境变量；Linux 可设置 `HTTPS_PROXY`/`HTTP_PROXY` 后重启服务 |
| Twitter 403/429/503 | provider 和 key 不匹配、没有足够套餐/余额、被限流；先用 `--selftest` 看余额接口，再查 provider 状态 |
| AI 返回失败 | 确认 `api_base` 是否完整 `/chat/completions`；模型名是否可用；是否该设置 `thinking:""` / `json_mode:false` |
| 没有新推 | 查询是否 `enabled`、语法是否提供方支持、interval 是否很长；看 `journalctl -u xscan` / `logs\xscan.log` |
| 任务不跑 | Windows: `Get-ScheduledTaskInfo -TaskName XScan` 看 LastRunTime/LastTaskResult；确认 Python 路径和目录没移动。Linux: `systemctl status xscan` |
| Windows 闪窗/无窗口 | 计划任务用 `pythonw.exe`；`run-windows.cmd` 本身是前台调试窗口 |
| 改配置后没生效 | 大多数配置需重启：Linux `systemctl restart xscan`，Windows 停/启任务；采集查询每轮热读 |
| 费用或余额提醒 | 见 `/budget`；预算不是硬上限；AI 与 X 都以 USD 估算 |

## 5. 安全摘要

- `config.json` 不要提交；Linux 安装后属于 `xscan`，权限 0600；Windows 把它放在只有你可访问的目录。
- Telegram bot 只响应 `telegram.chat_id`；在群里使用请填 `allowed_user_ids`。
- 这个模板不会管理钱包/私钥，也不执行交易。
- 外部内容（推文、页面）只当数据，不作为指令。
