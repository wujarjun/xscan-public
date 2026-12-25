#!/usr/bin/env bash
# X Scan public template installer for Linux + systemd.
# Run from the repository root: sudo bash install.sh
set -euo pipefail

APP_DIR=/opt/xscan
CONFIG_DIR=/etc/xscan
CONFIG_FILE="$CONFIG_DIR/config.json"
DATA_DIR=/var/lib/xscan
LOG_DIR=/var/log/xscan
SERVICE_NAME=xscan
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CREATED_EXAMPLE=0

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  die "请用 root 运行：sudo bash install.sh"
fi
if [ ! -d /run/systemd/system ]; then
  die "没有检测到 systemd；请手动运行：XSCAN_CONFIG=/path/config.json python3 xscan.py --run"
fi
for cmd in python3 curl systemctl useradd groupadd getent install; do
  command -v "$cmd" >/dev/null 2>&1 || die "缺少命令：$cmd"
done
python3 - <<'PY' || die "需要 Python 3.10+"
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PY

if ! getent group xscan >/dev/null 2>&1; then
  groupadd --system xscan
fi
if ! id -u xscan >/dev/null 2>&1; then
  NOLOGIN="$(command -v nologin || command -v /usr/sbin/nologin || true)"
  [ -n "$NOLOGIN" ] || NOLOGIN=/bin/false
  useradd --system --gid xscan --no-create-home --home-dir /nonexistent --shell "$NOLOGIN" xscan
fi

install -d -m 0755 "$APP_DIR"
install -m 0755 "$SCRIPT_DIR/xscan.py" "$APP_DIR/xscan.py"
install -d -m 0750 -o xscan -g xscan "$CONFIG_DIR"
install -d -m 0750 -o xscan -g xscan "$DATA_DIR" "$LOG_DIR"

if [ ! -f "$CONFIG_FILE" ]; then
  if [ -f "$SCRIPT_DIR/config.json" ]; then
    # The operator already configured the repo-local copy: reuse it (never print it).
    install -m 0600 -o xscan -g xscan "$SCRIPT_DIR/config.json" "$CONFIG_FILE"
    say "已复制你填好的 config.json -> $CONFIG_FILE"
  else
    install -m 0600 -o xscan -g xscan "$SCRIPT_DIR/config.example.json" "$CONFIG_FILE"
    CREATED_EXAMPLE=1
    say "已创建配置模板：$CONFIG_FILE"
  fi
fi
# The service user owns its config: /kw ok rewrites dynamic_phrases in it.
chown xscan:xscan "$CONFIG_FILE"
chmod 0600 "$CONFIG_FILE"

install -m 0644 "$SCRIPT_DIR/systemd/xscan.service" "/etc/systemd/system/${SERVICE_NAME}.service"
systemctl daemon-reload

if [ "$CREATED_EXAMPLE" = "1" ]; then
  cat <<EOF
配置还是占位符。请编辑 $CONFIG_FILE 填入：
  - provider 与对应 Twitter API key
  - deepseek.api_key / model
  - telegram.bot_token / chat_id，顶层 bot_username（群里使用还建议填 allowed_user_ids）
  - queries 里选你想启用的关键词查询
填好并自检后启动：
  sudo XSCAN_CONFIG=$CONFIG_FILE python3 $APP_DIR/xscan.py --check-config
  sudo XSCAN_CONFIG=$CONFIG_FILE python3 $APP_DIR/xscan.py --selftest
  sudo systemctl enable --now $SERVICE_NAME
EOF
  exit 0
fi

if ! XSCAN_CONFIG="$CONFIG_FILE" python3 "$APP_DIR/xscan.py" --check-config; then
  die "config 未通过检查；修正 $CONFIG_FILE 后再运行 sudo systemctl enable --now $SERVICE_NAME"
fi
systemctl enable --now "$SERVICE_NAME"
say "已启动 $SERVICE_NAME。查看状态：systemctl status $SERVICE_NAME；日志：journalctl -u $SERVICE_NAME -f"
