# Changelog

## 0.2.4 — 2026-12-27

- Synced the current scanner with the 12-26/12-27 improvements: per-section digest bubbles, `/watchopen` status table with per-account unfollow buttons, inline `/menu` unfollow links and bold project names, and optional `requests` keep-alive for faster Telegram calls (curl fallback remains).
- Added Q19–Q20 generic launch-action / launch-soon queries. Example configs now contain 19 queries (18 enabled; Q5 disabled).
- Corrected cost accounting: AI and X costs are both USD; `deepseek.price_input_usd_per_million` / `price_output_usd_per_million` are configurable (default 0.30 / 1.20). All DeepSeek calls are charged to the budget, including retries.
- Reliability: retry malformed judge responses once and mark permanent failures; safe pagination high-water updates; push failure retries (max 3 in 30 minutes, `pushes.attempts`); `/watchupd` split messages and countdown; pause respects automatic summaries; case-insensitive watch dedupe; paused/blocked watches no longer leak queued events.
- Removed the obsolete `budget.cny_per_usd` setting from example configs.

## 0.2.3 — 2026-12-26

- Added five X Layer post-quantum topic queries (Q14–Q18): X Layer quantum news, quantum launchpads, ML-DSA/SLH-DSA verification stack, known projects (QORBIT/LambFun/Goantum/QFoundry/PQCX/PQ20/QINX/vectdotfun), and OKX anti-quantum identity SBT.
- Example configs now contain 17 queries (16 enabled; Q5 disabled).

## 0.2.2 — 2026-12-26

- Removed website-change monitoring and its Telegram notifications entirely. `/watch` only tracks X posts.
- Existing watchlist data and website fields are left harmless; no site fetch or `site_change` event is created.

## 0.2.1 — 2026-12-26

- Scoring precision: KOL/third-party recaps, explanations, summaries, rumor clarifications and old-news reposts are not tagged `new_mechanism` or `official`, and normally receive priority 3–4 unless they add genuinely new timing, entry, rules or actions.
- `official` is reserved for tweets authored by the project's official account.

## 0.2.0 — 2026-12-26

- Finished-product documentation: `docs/FEATURES.md`, `docs/ARCHITECTURE.md`, `docs/DEPLOYMENT.md`.
- Added Windows 10/11 support:
  - `config.windows.example.json` with relative `data/` and `logs/` paths
  - `run-windows.cmd` for foreground use
  - `install-windows.ps1` to validate config and register an AtLogOn `XScan` scheduled task using `pythonw.exe`
  - Windows default config path: `config.json` next to `xscan.py`
- Included all 12 current production keyword queries (11 enabled, Q5 disabled) in both example configs. No personal watchlist, focus keywords, dynamic keywords, DB or logs are shipped.
- Updated `docs/AI_IMPORT.md` for Linux and Windows, and documented proxy needs for Telegram on Windows.
- Tests now also cover Windows files, current query parity, and no personal keywords.

## 0.1.3 — 2026-12-26

- Added `/kw view` / `/kw list` overview, `/kw add <word>` (adds to Q7 dynamic query), `/kw candidates`.
- Added `/focus add|del|list` for priority/focus keywords.

## 0.1.2 — 2026-12-25

- Corrected README field paths and selftest description.
- Fixed default install so `/kw ok` / `/kw add` / `/focus` can rewrite `/etc/xscan/config.json`.
- Restricted bot updates to the configured Telegram chat; optional `allowed_user_ids`.
- Replaced hard-coded `/tmp` paths with `tempfile.gettempdir()`; SQLite parent directory auto-created.
- Documented that budget checks are not a global hard cap and that key-bearing curl arguments appear briefly in process args.

## 0.1.1 — 2026-12-25

- `/watchopen` and `/today` show raw tweet URLs instead of blue "原推文"/"来源推文" anchor text.

## 0.1.0 — 2026-12-25

- First public template extracted from the running X Scan instance.
- Keyword queries → AI judge → Telegram push → watchlist → 6h/24h digests.
- `queries`, Twitter provider, OpenAI-compatible AI endpoint and Telegram settings are configured in `config.example.json` / `config.json`.
- Commands: `/since`, `/last`, `/digest`, `/digest24`, `/watch`, `/watchsum`, `/watchopen`, `/today`, `/miss`, `/kw`, `/focus`, `/status`, `/budget`, `/pause`, `/resume`, `/help`.
- Added offline `--check-config`, `--selftest`, systemd unit and `install.sh`.
- Sanitized: no real API keys, bot tokens, chat ids, watchlist or database are included.
