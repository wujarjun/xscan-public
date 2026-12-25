# Changelog

## 0.1.0 — 2026-12-25

- First public template extracted from the running X Scan instance.
- Keyword queries → AI judge → Telegram push → watchlist → 6h/24h digests.
- `queries`, Twitter provider, OpenAI-compatible AI endpoint and Telegram settings are configured in `config.example.json` / `config.json`.
- Commands: `/since`, `/last`, `/digest`, `/digest24`, `/watch`, `/watchsum`, `/watchopen`, `/today`, `/miss`, `/kw`, `/status`, `/budget`, `/pause`, `/resume`, `/help`.
- Added offline `--check-config`, `--selftest`, systemd unit and `install.sh`.
- Sanitized: no real API keys, bot tokens, chat ids, watchlist or database are included.
