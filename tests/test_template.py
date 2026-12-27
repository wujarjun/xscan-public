#!/usr/bin/env python3
"""Offline checks for the public X Scan template. No network or real keys."""
import copy
import json
import os
from pathlib import Path
import py_compile
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "xscan.py"
EXAMPLE = ROOT / "config.example.json"
WIN_EXAMPLE = ROOT / "config.windows.example.json"


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("ok -", msg)


def run_check_config(cfg_path):
    env = dict(os.environ)
    env["XSCAN_CONFIG"] = str(cfg_path)
    return subprocess.run(
        [sys.executable, str(SRC), "--check-config"],
        env=env, text=True, capture_output=True, timeout=30,
    )


def main():
    py_compile.compile(str(SRC), doraise=True)
    print("ok - xscan.py compiles")

    cfg = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    check(cfg["provider"] == "tweetapi", "example uses built-in default provider")
    check(cfg["tweetapi_key"].startswith("PASTE_"), "example Twitter key is a placeholder")
    check(cfg["deepseek"]["api_key"].startswith("PASTE_"), "example AI key is a placeholder")
    check(cfg["telegram"]["bot_token"].startswith("PASTE_"), "example bot token is a placeholder")
    check(cfg["telegram"]["chat_id"].startswith("PASTE_"), "example chat id is a placeholder")
    check(cfg["queries"] and len(cfg["queries"]) == 19, "example has 19 starter queries")
    check(sum(1 for q in cfg["queries"] if q.get("enabled")) == 18
          and next(q for q in cfg["queries"] if q["id"] == "Q5")["enabled"] is False,
          "example keeps current queries (18 enabled, Q5 off)")
    ids = [q["id"] for q in cfg["queries"]]
    check(len(ids) == len(set(ids)), "query ids are unique")
    check(all(len(q["query"]) <= 512 for q in cfg["queries"]), "all example queries <= 512 chars")
    check(all(int(q["interval_sec"]) >= 10 for q in cfg["queries"]), "intervals >= 10s")
    check(cfg["digest"].get("daily_times") == ["08:00"], "24h digest defaults to 08:00 Beijing")
    check(cfg.get("focus_keywords") == [] and cfg.get("dynamic_phrases") == [],
          "example has no personal focus/dynamic keywords")

    win = json.loads(WIN_EXAMPLE.read_text(encoding="utf-8"))
    check(win["queries"] == cfg["queries"], "Windows example has the same current queries")
    check(win["paths"] == {"db": "data/xscan.db", "log": "logs", "heartbeat": "data"},
          "Windows example uses relative paths")
    check(win["focus_keywords"] == [] and win["dynamic_phrases"] == [],
          "Windows example has no personal keywords")

    with tempfile.TemporaryDirectory(prefix="xscan-test-") as td:
        td = Path(td)
        # The shipped example must FAIL its offline check because it still has placeholders.
        r = run_check_config(EXAMPLE)
        check(r.returncode == 1 and "CONFIG ERROR" in r.stdout, "example placeholders are rejected")
        check("PASTE_" in r.stdout or "missing" in r.stdout, "placeholder error is actionable")

        # A fully filled config must PASS the offline check without network.
        good = copy.deepcopy(cfg)
        good["tweetapi_key"] = "test-twitter-key"
        good["deepseek"]["api_key"] = "test-ai-key"
        good["telegram"]["bot_token"] = "123456:test-token"
        good["telegram"]["chat_id"] = "123456789"
        good["bot_username"] = "test_xscan_bot"
        good["paths"] = {
            "db": str(td / "data" / "xscan.db"),
            "log": str(td / "logs"),
            "heartbeat": str(td / "data"),
        }
        good_path = td / "valid.json"
        good_path.write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")
        r = run_check_config(good_path)
        check(r.returncode == 0 and "OK" in r.stdout, "filled config passes check-config")

        # Common config mistakes must fail clearly.
        bad = copy.deepcopy(good)
        bad["queries"][0]["query"] = "x" * 513
        bad_path = td / "bad.json"
        bad_path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        r = run_check_config(bad_path)
        check(r.returncode != 0 and "longer than 512" in r.stdout, "overlong query is rejected")

        bad = copy.deepcopy(good)
        bad["provider"] = "not-a-provider"
        bad_path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        r = run_check_config(bad_path)
        check(r.returncode != 0 and "provider must be" in r.stdout, "unknown provider is rejected")

        bad = copy.deepcopy(good)
        bad["deepseek"]["api_key"] = "PASTE_DEEPSEEK_API_KEY"
        bad_path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        r = run_check_config(bad_path)
        check(r.returncode != 0 and "deepseek.api_key" in r.stdout, "unfilled AI key is rejected")

        bad = copy.deepcopy(good)
        bad["bot_username"] = "your_bot_username"
        bad_path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        r = run_check_config(bad_path)
        check(r.returncode != 0 and "bot_username" in r.stdout, "unfilled bot username is rejected")

        env = dict(os.environ)
        env["XSCAN_CONFIG"] = str(good_path)
        probe = subprocess.run(
            [sys.executable, "-c",
             "import xscan; assert xscan.allowed_user(1); "
             "xscan.CFG['allowed_user_ids']=[2]; assert xscan.allowed_user('2'); "
             "assert not xscan.allowed_user(3); print('ok')"],
            cwd=str(ROOT), env=env, text=True, capture_output=True, timeout=30,
        )
        check(probe.returncode == 0 and "ok" in probe.stdout, "optional Telegram user allowlist works")

        kwprobe = subprocess.run(
            [sys.executable, "-c",
             "import json, xscan; con=xscan.connect(); xscan.ensure_schema(con); "
             "xscan.add_dynamic_keyword(con, 'pqc test'); "
             "cfg=json.load(open(xscan.CFG_PATH, encoding='utf-8')); "
             "assert 'pqc test' in cfg['dynamic_phrases']; "
             "assert any(q.get('id')=='Q7' and 'pqc test' in q['query'] for q in cfg['queries']); "
             "assert '已添加' in xscan.add_focus_keyword('ink'); "
             "assert xscan.focus_keywords()==['ink']; "
             "assert '已删除' in xscan.remove_focus_keyword('INK'); "
             "assert xscan.focus_keywords()==[]; print('ok')"],
            cwd=str(ROOT), env=env, text=True, capture_output=True, timeout=30,
        )
        check(kwprobe.returncode == 0 and "ok" in kwprobe.stdout,
              "keyword add, focus add/delete, and Q7 query update work: "
              + (kwprobe.stderr or kwprobe.stdout)[-1000:])

    # Files a GitHub repository should contain.
    for f in ("README.md", "LICENSE", "install.sh", "install-windows.ps1",
              "run-windows.cmd", "config.windows.example.json", "docs/AI_IMPORT.md",
              "docs/FEATURES.md", "docs/ARCHITECTURE.md", "docs/DEPLOYMENT.md",
              "systemd/xscan.service", ".gitignore"):
        check((ROOT / f).is_file(), "present: " + f)
    check(not (ROOT / "config.json").exists(), "no filled config.json is shipped")
    for name in ("install-windows.ps1", "run-windows.cmd"):
        data = (ROOT / name).read_bytes()
        check(all(b < 128 for b in data) and b"\r\n" in data,
              name + " is ASCII with CRLF")
    print("ALL TEMPLATE CHECKS PASSED")


if __name__ == "__main__":
    main()
