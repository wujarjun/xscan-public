#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X Scan 开源模板：采集 → AI 判读 → TG 推送 → 关注列表 → 定时总结 → 关键词治理。

纯 Python 标准库 + curl。Linux 默认读取 /etc/xscan/config.json，Windows 默认读取
脚本同目录的 config.json；本地运行也可用 XSCAN_CONFIG=./config.json 指定。
所有密钥都在 config.json，源码不含密钥。

TG 命令：
  /since     自上次总结以来的项目（附上次总结跳转）
  /last      上次总结的跳转链接
  /watchupd  立刻刷新关注列表并汇总进度
  /watch     关注 @handle 或 0xCA
  /unwatch   暂停关注
  /list      关注列表
  /status    采集状态
  /budget    今日预算
  /digest    立刻发一份 6h 总结
  /miss      漏推分析，生成关键词候选
  /kw        关键词候选：list / ok / no / report
  /pause /resume
"""
import argparse
import hashlib
import html as html_lib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

try:
    import requests as _requests
except Exception:
    _requests = None

BJ = timezone(timedelta(hours=8))
UTC = timezone.utc
if os.name == 'nt':
    _default_cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
else:
    _default_cfg = '/etc/xscan/config.json'
CFG_PATH = os.environ.get('XSCAN_CONFIG', _default_cfg)
BEAT_LOCK = threading.Lock()
STOP = threading.Event()
TWEX_SEARCH_LOCK = threading.Lock()
TWEX_SEARCH_LAST = 0.0
TWEETAPI_SEARCH_LOCK = threading.Lock()
TWEETAPI_SEARCH_LAST = 0.0
TG_LOCAL = threading.local()

with open(CFG_PATH, encoding='utf-8') as _f:
    CFG = json.load(_f)


def load_cfg_file():
    with open(CFG_PATH, encoding='utf-8') as f:
        return json.load(f)


def _looks_unfilled(value):
    s = str(value or '').strip().lower()
    return (not s) or s.startswith(('paste', 'replace', 'your_', 'todo')) or 'paste_' in s


def validate_config(cfg=None):
    """Return a list of missing/invalid settings. Never prints secret values."""
    cfg = CFG if cfg is None else cfg
    errors = []
    provider = str(cfg.get('provider') or 'tweetapi').lower()
    key_fields = {
        'tweetapi': 'tweetapi_key',
        'twexapi': 'twexapi_key',
        'twitterapi': 'twitterapi_key',
    }
    if provider not in key_fields:
        errors.append('provider must be tweetapi, twexapi or twitterapi')
    elif _looks_unfilled(cfg.get(key_fields[provider])):
        errors.append('missing %s for provider %s' % (key_fields[provider], provider))
    ai = cfg.get('deepseek') or {}
    if _looks_unfilled(ai.get('api_key')):
        errors.append('missing deepseek.api_key')
    if _looks_unfilled(ai.get('model')):
        errors.append('missing deepseek.model')
    tg = cfg.get('telegram') or {}
    if _looks_unfilled(tg.get('bot_token')):
        errors.append('missing telegram.bot_token')
    if _looks_unfilled(tg.get('chat_id')):
        errors.append('missing telegram.chat_id')
    if _looks_unfilled(cfg.get('bot_username')):
        errors.append('missing bot_username')
    queries = cfg.get('queries')
    if not isinstance(queries, list) or not queries:
        errors.append('queries must be a non-empty list')
    else:
        seen = set()
        for i, q in enumerate(queries):
            if not isinstance(q, dict):
                errors.append('queries[%d] must be an object' % i)
                continue
            qid = str(q.get('id') or '').strip()
            if not qid:
                errors.append('queries[%d] missing id' % i)
            elif qid in seen:
                errors.append('duplicate query id %s' % qid)
            seen.add(qid)
            if not str(q.get('query') or '').strip():
                errors.append('queries[%d] missing query' % i)
            elif len(str(q['query'])) > 512:
                errors.append('queries[%d] query longer than 512 chars' % i)
            try:
                if int(q.get('interval_sec', 0)) < 10:
                    errors.append('queries[%d] interval_sec must be >= 10' % i)
            except Exception:
                errors.append('queries[%d] interval_sec is not a number' % i)
    paths = cfg.get('paths') or {}
    for name in ('db', 'log', 'heartbeat'):
        if _looks_unfilled(paths.get(name)):
            errors.append('missing paths.%s' % name)
    return errors


DB = CFG['paths']['db']
LOGDIR = CFG['paths']['log']
BEAT = os.path.join(CFG['paths']['heartbeat'], 'heartbeat.json')
TG_TOKEN = CFG['telegram']['bot_token']
TG_CHAT = str(CFG['telegram']['chat_id'])
BOT_USERNAME = str(CFG.get('bot_username') or 'your_bot_username').lstrip('@')


def allowed_user(user_id):
    """Optional allowlist of Telegram numeric user ids; empty means any member of TG_CHAT."""
    ids = CFG.get('allowed_user_ids') or []
    return (not ids) or (str(user_id) in {str(x) for x in ids})

CAT = {
    'new_project': '新项目',
    'token_launch': '发币',
    'kol_launch': '账号发币',
    'project_update': '项目更新',
    'alpha': 'Alpha',
    'noise': '噪音',
}

HELP_TEXT = (
    'X 扫推命令\n'
    '\n📊 扫推\n'
    '/status                 采集状态\n'
    '/budget                 今日花费\n'
    '/pause /resume          暂停/恢复采集\n'
    '/digest                 立刻发一份 6h 总结（测试）\n'
    '/digest24               立刻发一份 24h 总结（每天 08:00 自动）\n'
    '/since [4]              自上次总结以来的项目 + 上次总结链接（加 4 只看 4 星+）\n'
    '/last                   跳转到上次总结（引用条）\n'
    '\n👀 关注列表\n'
    '/menu                   关注列表管理（按钮添加/删除）\n'
    '/watch @handle           添加关注\n'
    '/watch 0xCA             按合约添加\n'
    '/list [all|paused]      查看关注（默认 active）\n'
    '/unwatch <handle|CA|id> 暂停关注\n'
    '/delwatch <handle|CA|id> 删除关注\n'
    '/note <handle|CA|id> [内容] 备注（不填查看，- 清空）\n'
    '/editwatch <旧handle|id> <新@handle> 手动改项目推特\n'
    '/watchupd               立刻刷新关注并 AI 总结\n'
    '/watchsum [小时]        已关注项目推特更新总结（默认24h）\n'
    '/watchopen [小时]       已关注账号开放状态：已开/待开/没时间/人物\n'
    '/today                  今天已关注项目的待开放时间\n'
    '\n🚫 屏蔽\n'
    '/block @handle          屏蔽作者（不再推送/总结）\n'
    '/unblock @handle        解除屏蔽\n'
    '/blocked                屏蔽列表\n'
    '\n🔍 漏推 / 关键词\n'
    '/miss <推文链接/ID>     漏推分析，生成候选词\n'
    '/kw list|view           查看当前查询、动态关键词、优先关键词\n'
    '/kw add <关键词>        直接添加并启用动态关键词（Q7）\n'
    '/kw candidates          候选词列表\n'
    '/kw ok <id>             启用候选词\n'
    '/kw no <id>             拒绝候选词\n'
    '/kw report              关键词统计 + AI 建议\n'
    '/focus add|del <词>     添加/删除优先关键词（例如 ink）\n'
    '/focus list             查看优先关键词'
)

TG_COMMANDS = [
    {'command': 'menu', 'description': '关注列表管理（按钮添加/删除）'},
    {'command': 'since', 'description': '自上次总结以来的项目'},
    {'command': 'last', 'description': '跳转到上次总结'},
    {'command': 'watchupd', 'description': '立刻刷新关注列表'},
    {'command': 'watchsum', 'description': '已关注项目推特更新总结'},
    {'command': 'watchopen', 'description': '已关注账号开放状态'},
    {'command': 'today', 'description': '今天已关注项目的待开放时间'},
    {'command': 'watch', 'description': '添加关注 @handle 或 CA'},
    {'command': 'list', 'description': '查看关注列表'},
    {'command': 'delwatch', 'description': '删除关注'},
    {'command': 'note', 'description': '给关注项目加备注'},
    {'command': 'editwatch', 'description': '手动修改项目推特'},
    {'command': 'blocked', 'description': '查看屏蔽列表'},
    {'command': 'block', 'description': '屏蔽作者'},
    {'command': 'unblock', 'description': '解除屏蔽'},
    {'command': 'status', 'description': '采集状态'},
    {'command': 'budget', 'description': '今日花费'},
    {'command': 'digest', 'description': '立刻发一份 6h 总结'},
    {'command': 'digest24', 'description': '立刻发一份 24h 总结'},
    {'command': 'miss', 'description': '漏推分析'},
    {'command': 'kw', 'description': '查看/添加关键词'},
    {'command': 'focus', 'description': '优先关键词添加与删除'},
    {'command': 'pause', 'description': '暂停采集'},
    {'command': 'resume', 'description': '恢复采集'},
    {'command': 'help', 'description': '命令帮助'},
]

TAG_LABEL = {
    'launchpad': '发射台',
    'new_mechanism': '新机制',
    'backed': '有背书',
    'official': '官方',
    'audit': '已审计',
    'meme': 'meme',
    'preview': '预告',
    'premint': '可准备',
    'earlymint': '早期mint',
}


# ---------- 基础 ----------
def log(msg):
    line = datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S') + ' ' + str(msg)
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, 'xscan.log'), 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def now_iso():
    return datetime.now(UTC).isoformat()


def today_utc():
    return datetime.now(UTC).strftime('%Y-%m-%d')


def fmt_time(s):
    if not s:
        return ''
    try:
        return datetime.fromisoformat(str(s).replace('Z', '+00:00')).astimezone(BJ).strftime('%m-%d %H:%M')
    except Exception:
        pass
    try:
        return datetime.strptime(str(s), '%a %b %d %H:%M:%S %z %Y').astimezone(BJ).strftime('%m-%d %H:%M')
    except Exception:
        return str(s)[:16]


def connect():
    try:
        os.makedirs(os.path.dirname(os.path.abspath(DB)), exist_ok=True)
    except Exception:
        pass
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA busy_timeout=30000')
    return con


def ensure_schema(con):
    con.executescript('''
CREATE TABLE IF NOT EXISTS tweets (id TEXT PRIMARY KEY, created_at TEXT, author TEXT, author_id TEXT, followers INTEGER, blue INTEGER, text TEXT, url TEXT, lang TEXT, metrics_json TEXT, raw_json TEXT, matched_terms TEXT, first_seen TEXT);
CREATE TABLE IF NOT EXISTS judgments (tweet_id TEXT PRIMARY KEY, relevant INTEGER, category TEXT, stars INTEGER, confidence REAL, reason TEXT, project_name TEXT, project_handle TEXT, ca TEXT, chain TEXT, red_flags TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER, cost_usd REAL, created_at TEXT, ai_stars INTEGER, project_id INTEGER, opportunity_stars INTEGER, opportunity_type TEXT, action TEXT, action_deadline TEXT, priority_stars INTEGER, certainty_stars INTEGER);
CREATE TABLE IF NOT EXISTS projects (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, handle TEXT, domain TEXT, ca TEXT, chain TEXT, stage TEXT, confidence REAL, first_seen TEXT, last_update TEXT, meta_json TEXT);
CREATE TABLE IF NOT EXISTS signals (id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER, tweet_id TEXT, source TEXT, url TEXT, text TEXT, seen_at TEXT);
CREATE TABLE IF NOT EXISTS pushes (tweet_id TEXT PRIMARY KEY, chat_id TEXT, message_id TEXT, pushed_at TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS watchlist (id INTEGER PRIMARY KEY AUTOINCREMENT, handle TEXT, user_id TEXT, project_name TEXT, website TEXT, ca TEXT, chain TEXT, added_at TEXT, added_from_tweet TEXT, notes TEXT, status TEXT DEFAULT 'active');
CREATE TABLE IF NOT EXISTS watch_events (id INTEGER PRIMARY KEY AUTOINCREMENT, watch_id INTEGER, kind TEXT, detected_at TEXT, summary TEXT, url TEXT, pushed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS keywords (id INTEGER PRIMARY KEY AUTOINCREMENT, query TEXT, enabled INTEGER, source TEXT, added_at TEXT, stats_json TEXT);
CREATE TABLE IF NOT EXISTS budget (day TEXT PRIMARY KEY, x_cost_usd REAL, ai_cost_usd REAL, calls INTEGER, tweets INTEGER);
CREATE TABLE IF NOT EXISTS query_state (query_id TEXT PRIMARY KEY, last_max_id TEXT, last_run_at TEXT, last_status TEXT);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS blocked_users (author TEXT PRIMARY KEY, handle TEXT, added_at TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS cand3_log (tweet_id TEXT PRIMARY KEY, sent_at TEXT, batch_id TEXT);
''')
    # recompute_project_stars runs correlated subqueries on every startup.
    # Without these indexes a 31k-row DB took long enough to trip the
    # 10-minute heartbeat watchdog, which restarted the service in a loop.
    con.executescript('''
CREATE INDEX IF NOT EXISTS idx_signals_tweet ON signals(tweet_id);
CREATE INDEX IF NOT EXISTS idx_signals_project ON signals(project_id);
CREATE INDEX IF NOT EXISTS idx_judgments_project ON judgments(project_id);
CREATE INDEX IF NOT EXISTS idx_projects_ca ON projects(ca);
CREATE INDEX IF NOT EXISTS idx_projects_handle ON projects(handle);
CREATE INDEX IF NOT EXISTS idx_projects_name ON projects(name);
''')
    cols = [r['name'] for r in con.execute('PRAGMA table_info(watchlist)')]
    for name, typ in [('last_tweet_id', 'TEXT'), ('website_hash', 'TEXT'), ('last_checked', 'TEXT'), ('meta_json', 'TEXT')]:
        if name not in cols:
            con.execute('ALTER TABLE watchlist ADD COLUMN %s %s' % (name, typ))
    jcols = [r['name'] for r in con.execute('PRAGMA table_info(judgments)')]
    if 'tags' not in jcols:
        con.execute('ALTER TABLE judgments ADD COLUMN tags TEXT')
    if 'ai_stars' not in jcols:
        con.execute('ALTER TABLE judgments ADD COLUMN ai_stars INTEGER')
    if 'project_id' not in jcols:
        con.execute('ALTER TABLE judgments ADD COLUMN project_id INTEGER')
    for name, typ in [('opportunity_stars', 'INTEGER'), ('opportunity_type', 'TEXT'),
                      ('action', 'TEXT'), ('action_deadline', 'TEXT'),
                      ('priority_stars', 'INTEGER'), ('certainty_stars', 'INTEGER')]:
        if name not in jcols:
            con.execute('ALTER TABLE judgments ADD COLUMN %s %s' % (name, typ))
    pcols = [r['name'] for r in con.execute('PRAGMA table_info(pushes)')]
    if 'attempts' not in pcols:
        con.execute('ALTER TABLE pushes ADD COLUMN attempts INTEGER DEFAULT 0')
    con.commit()
    recompute_project_stars(con)


def recompute_project_stars(con):
    """把星级从“单条推文”升为“项目级”：项目历史最高星；并回填 project_id/ai_stars。"""
    con.execute('UPDATE judgments SET ai_stars=stars WHERE ai_stars IS NULL')
    con.execute(
        'UPDATE judgments SET project_id=(SELECT s.project_id FROM signals s '
        'WHERE s.tweet_id=judgments.tweet_id ORDER BY s.id LIMIT 1) WHERE project_id IS NULL')
    for col in ('ca', 'handle', 'name'):
        jcol = 'ca' if col == 'ca' else ('project_handle' if col == 'handle' else 'project_name')
        con.execute(
            'UPDATE judgments SET project_id=(SELECT p.id FROM projects p '
            'WHERE p.' + col + '=judgments.' + jcol + ' AND p.' + col + '<>\'\' LIMIT 1) '
            'WHERE project_id IS NULL AND judgments.relevant=1 AND judgments.' + jcol + '<>\'\'')
    rows = con.execute(
        'SELECT project_id, MAX(ai_stars) m FROM judgments '
        'WHERE project_id IS NOT NULL GROUP BY project_id').fetchall()
    for r in rows:
        con.execute('UPDATE judgments SET stars=? WHERE project_id=? AND stars<>?',
                    (int(r['m'] or 1), r['project_id'], int(r['m'] or 1)))
    con.commit()


def get_setting(con, key, default=None):
    row = con.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row['value'] if row else default


def set_setting(con, key, value):
    con.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))
    con.commit()


def beat(section, **kw):
    with BEAT_LOCK:
        data = {}
        try:
            with open(BEAT, encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            pass
        item = {'ts': time.time(), 'iso': now_iso()}
        item.update(kw)
        data[section] = item
        try:
            os.makedirs(os.path.dirname(BEAT), exist_ok=True)
            tmp = BEAT + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, BEAT)
        except Exception:
            pass


# ---------- HTTP ----------
def _curl_json(url, headers=None, data_file=None, timeout=40, retries=4):
    tmp = os.path.join(tempfile.gettempdir(), 'xs-resp-%d-%d.json' % (os.getpid(), threading.get_ident()))
    cmd = ['curl', '-s', '-o', tmp, '-w', '%{http_code}', '--max-time', str(timeout)]
    for k, v in (headers or {}).items():
        cmd += ['-H', '%s: %s' % (k, v)]
    if data_file:
        cmd += ['-X', 'POST', '--data-binary', '@' + data_file, '-H', 'Content-Type: application/json']
    cmd.append(url)
    last = ''
    for attempt in range(max(1, int(retries))):
        p = subprocess.run(cmd, capture_output=True, text=True)
        code = (p.stdout or '').strip()
        try:
            with open(tmp, encoding='utf-8') as f:
                body = json.load(f)
        except Exception:
            body = None
        if code == '200' and isinstance(body, dict):
            try:
                os.unlink(tmp)
            except Exception:
                pass
            return code, body
        last = 'code=%s body=%.120s' % (code, (p.stdout or '') if not body else str(body)[:120])
        if attempt + 1 < max(1, int(retries)):
            time.sleep(5 * (attempt + 1) if code == '429' else 2 * (attempt + 1))
    try:
        os.unlink(tmp)
    except Exception:
        pass
    log('HTTP FAIL ' + last)
    return (code or '000'), body


def _provider():
    return str(CFG.get('provider') or 'twitterapi').lower()


def _as_int(value, default=0):
    try:
        return int(value)
    except Exception:
        return default


def _twexapi_json(url, body=None, timeout=20):
    """Serialize TwexAPI requests and retry rate-limit/busy responses.

    Free plans allow one search per 10 seconds.  Retries happen inside the
    same lock so another thread cannot consume the key's search slot while
    this request is waiting.
    """
    global TWEX_SEARCH_LAST
    auth = {'Authorization': 'Bearer ' + str(CFG.get('twexapi_key') or '')}
    last_code, last_data = '000', None
    with TWEX_SEARCH_LOCK:
        for attempt in range(4):
            wait = 10.5 - (time.monotonic() - TWEX_SEARCH_LAST)
            if wait > 0:
                time.sleep(wait)
            path = None
            try:
                if body is None:
                    code, data = _curl_json(url, auth, timeout=timeout, retries=1)
                else:
                    fd, path = tempfile.mkstemp(prefix='xs-twex-', suffix='.json')
                    with os.fdopen(fd, 'w', encoding='utf-8') as f:
                        json.dump(body, f, ensure_ascii=False)
                    code, data = _curl_json(url, auth, data_file=path, timeout=timeout, retries=1)
            finally:
                if path:
                    try:
                        os.unlink(path)
                    except Exception:
                        pass
                TWEX_SEARCH_LAST = time.monotonic()
            last_code, last_data = code, data
            if code == '200' and isinstance(data, dict) and _as_int(data.get('code')) == 200:
                return code, data
            if code not in ('429', '503', '000'):
                return code, data
            if attempt < 3:
                wait_s = 4.0 + attempt * 3.0
                if isinstance(data, dict):
                    m = re.search(r'Retry after\s+([\d.]+)\s+seconds', str(data.get('msg') or data.get('message') or ''))
                    if m:
                        try:
                            wait_s = max(wait_s, float(m.group(1)) + 2.0)
                        except Exception:
                            pass
                time.sleep(wait_s)
    return last_code, last_data


def _twexapi_search(query, cursor=''):
    """TwexAPI search with a process-wide 1-request/10s throttle."""
    body = {'searchTerms': [query], 'sortBy': 'Latest', 'next_cursor': cursor or ''}
    code, data = _twexapi_json('https://api.twexapi.io/twitter/advanced_search/page', body=body, timeout=25)
    if code == '200' and isinstance(data, dict) and _as_int(data.get('code')) == 200:
        out = []
        for t in (data.get('data') or []):
            u = t.get('user') or {}
            tid = str(t.get('tweet_id') or t.get('id') or '')
            sn = str(u.get('screen_name') or '')
            out.append({
                'id': tid,
                'text': t.get('full_text') or t.get('text') or '',
                'createdAt': t.get('created_at') or t.get('created_at_datetime') or '',
                'url': ('https://x.com/%s/status/%s' % (sn, tid)) if sn else ('https://x.com/i/status/%s' % tid if tid else ''),
                'lang': t.get('lang') or '',
                'author': {
                    'id': str(u.get('id_str') or u.get('id') or ''),
                    'userName': sn,
                    'name': u.get('name') or '',
                    'followers': _as_int(u.get('followers_count')),
                    'isBlueVerified': bool(u.get('is_blue_verified') or u.get('is_verified')),
                },
                'retweetCount': _as_int(t.get('retweet_count')),
                'replyCount': _as_int(t.get('reply_count')),
                'likeCount': _as_int(t.get('favorite_count')),
                'quoteCount': _as_int(t.get('quote_count')),
                'viewCount': _as_int(t.get('view_count')),
                'bookmarkCount': _as_int(t.get('bookmark_count')),
                'isRetweet': bool(t.get('retweeted_tweet')),
                'isReply': bool(t.get('in_reply_to_user_id') or t.get('in_reply_to_screen_name')),
                'isQuote': bool(t.get('quoted_status_id_str') or t.get('quote')),
            })
        return '200', {
            'tweets': out,
            'has_next_page': bool(data.get('has_next_page')),
            'next_cursor': data.get('next_cursor') or '',
        }
    return code, data


def tw_balance():
    if _provider() == 'twexapi':
        return _twexapi_json('https://api.twexapi.io/balance', timeout=25)
    if _provider() == 'tweetapi':
        return _curl_json('https://api.tweetapi.com/tw-v2/account/usage',
                          {'X-API-Key': str(CFG.get('tweetapi_key') or '')}, timeout=25)
    return _curl_json('https://api.twitterapi.io/oapi/my/info', {'x-api-key': CFG['twitterapi_key']}, timeout=25)


def _tweetapi_search(query, cursor=''):
    """TweetAPI search: 1 API unit per call, max 5 searches/minute on the trial."""
    global TWEETAPI_SEARCH_LAST
    with TWEETAPI_SEARCH_LOCK:
        wait = 12.2 - (time.monotonic() - TWEETAPI_SEARCH_LAST)
        if wait > 0:
            time.sleep(wait)
        params = {'query': query, 'type': 'Latest'}
        if cursor:
            params['cursor'] = cursor
        url = 'https://api.tweetapi.com/tw-v2/search?' + urllib.parse.urlencode(params)
        code, data = _curl_json(url, {'X-API-Key': str(CFG.get('tweetapi_key') or '')}, timeout=35)
        TWEETAPI_SEARCH_LAST = time.monotonic()
    if code == '200' and isinstance(data, dict):
        out = []
        for t in (data.get('data') or []):
            a = t.get('author') or {}
            ca = t.get('createdAt') or ''
            try:
                dt = datetime.fromisoformat(str(ca).replace('Z', '+00:00'))
                ca = dt.strftime('%a %b %d %H:%M:%S %z %Y')
            except Exception:
                pass
            tid = str(t.get('id') or '')
            un = str(a.get('username') or '')
            out.append({
                'id': tid,
                'text': t.get('fullText') or t.get('text') or '',
                'createdAt': ca,
                'url': t.get('url') or (('https://x.com/%s/status/%s' % (un, tid)) if un and tid else ''),
                'lang': t.get('lang') or '',
                'author': {
                    'id': str(a.get('id') or ''),
                    'userName': un,
                    'name': a.get('name') or '',
                    'followers': _as_int(a.get('followerCount')),
                    'isBlueVerified': bool(a.get('isBlueVerified')),
                },
                'retweetCount': _as_int(t.get('retweetCount')),
                'replyCount': _as_int(t.get('replyCount')),
                'likeCount': _as_int(t.get('likeCount')),
                'quoteCount': _as_int(t.get('quoteCount')),
                'viewCount': _as_int(t.get('viewCount')),
                'bookmarkCount': _as_int(t.get('bookmarkCount')),
                'isRetweet': bool(t.get('isRetweet')),
                'isReply': bool(t.get('isReply')),
                'isQuote': bool(t.get('isQuote')),
            })
        pag = data.get('pagination') or {}
        nc = pag.get('nextCursor') or ''
        return '200', {'tweets': out, 'has_next_page': bool(out and nc), 'next_cursor': nc}
    return code, data


def tw_search(query, cursor=''):
    if _provider() == 'twexapi':
        return _twexapi_search(query, cursor)
    if _provider() == 'tweetapi':
        return _tweetapi_search(query, cursor)
    params = {'query': query, 'queryType': 'Latest'}
    if cursor:
        params['cursor'] = cursor
    url = 'https://api.twitterapi.io/twitter/tweet/advanced_search?' + urllib.parse.urlencode(params)
    return _curl_json(url, {'x-api-key': CFG['twitterapi_key']}, timeout=35)


def tw_tweet(tweet_id):
    if _provider() == 'tweetapi':
        url = 'https://api.tweetapi.com/tw-v2/tweet/details-by-ids?ids=' + urllib.parse.quote(str(tweet_id))
        code, data = _curl_json(url, {'X-API-Key': CFG['tweetapi_key']}, timeout=30)
        if code == '200' and data:
            arr = ((data.get('data') or {}).get('tweets') or [])
            return arr[0] if arr else None
        return None
    url = 'https://api.twitterapi.io/twitter/tweets?tweet_ids=' + urllib.parse.quote(str(tweet_id))
    code, data = _curl_json(url, {'x-api-key': CFG['twitterapi_key']}, timeout=30)
    if code == '200' and data:
        arr = data.get('tweets') or []
        return arr[0] if arr else None
    return None


def tweet_datetime(t):
    """解析 X 返回的 created_at 字符串。"""
    try:
        return datetime.strptime(t.get('createdAt') or '', '%a %b %d %H:%M:%S %z %Y')
    except Exception:
        return None


def tw_user_info(handle):
    h = str(handle or '').strip().lstrip('@')
    if _provider() == 'tweetapi':
        url = 'https://api.tweetapi.com/tw-v2/user/by-username?username=' + urllib.parse.quote(h)
        code, data = _curl_json(url, {'X-API-Key': CFG['tweetapi_key']}, timeout=8, retries=1)
        if code == '200' and data:
            u = data.get('data') or {}
            if isinstance(u, dict):
                url_items = []
                if u.get('website'):
                    url_items.append({'expanded_url': u['website']})
                for item in (u.get('bioUrls') or []):
                    if isinstance(item, str):
                        url_items.append({'expanded_url': item})
                    elif isinstance(item, dict):
                        url_items.append(item)
                return {
                    'rest_id': u.get('id'),
                    'name': u.get('name') or '',
                    'screen_name': u.get('username') or h,
                    'description': u.get('bio') or '',
                    'followers_count': _as_int(u.get('followerCount')),
                    'entities': {'url': {'urls': url_items}, 'description': {'urls': []}},
                    'url': u.get('website') or '',
                    'verified': bool(u.get('verified') or u.get('isBlueVerified')),
                }
        return None
    if _provider() == 'twexapi':
        url = 'https://api.twexapi.io/twitter/' + urllib.parse.quote(h) + '/about'
        code, data = _twexapi_json(url, timeout=25)
        if code == '200' and data:
            u = data.get('data') or {}
            if isinstance(u, dict):
                return {
                    'rest_id': u.get('id') or u.get('id_str') or u.get('rest_id'),
                    'name': u.get('name') or '',
                    'screen_name': u.get('screen_name') or u.get('username') or h,
                    'description': u.get('description') or u.get('bio') or '',
                    'followers_count': _as_int(u.get('followers_count') or u.get('followers')),
                    'entities': u.get('entities') or {},
                    'url': u.get('url') or u.get('website') or '',
                    'verified': bool(u.get('is_verified') or u.get('verified')),
                }
        return None
    url = 'https://api.twitterapi.io/twitter/user/info?userName=' + urllib.parse.quote(str(handle))
    code, data = _curl_json(url, {'x-api-key': CFG['twitterapi_key']}, timeout=25)
    if code == '200' and data:
        return data.get('data') or None
    return None


def discover_website(handle):
    u = tw_user_info(handle)
    if not u:
        return None
    cands = []
    for key in ('url', 'description'):
        for item in (((u.get('entities') or {}).get(key) or {}).get('urls') or []):
            cands.append(item.get('expanded_url') or item.get('url'))
    bio = u.get('profile_bio') or {}
    for item in (((bio.get('entities') or {}).get('description') or {}).get('urls') or []):
        cands.append(item.get('expanded_url') or item.get('url'))
    bad = ('x.com', 'twitter.com', 't.co', 'instagram.com', 't.me', 'discord.gg', 'discord.com')
    for c in cands:
        if not c:
            continue
        cl = c.lower()
        if any(b in cl for b in bad):
            continue
        return c
    m = re.search(r'https?://[^\s]+', u.get('description') or '')
    if m and not any(b in m.group(0).lower() for b in bad):
        return m.group(0)
    return None


def tg_call(method, params=None, timeout=40):
    base = str(((CFG.get('telegram') or {}).get('api_base')) or 'https://api.telegram.org').rstrip('/')
    url = '%s/bot%s/%s' % (base, TG_TOKEN, method)
    if _requests is not None:
        try:
            session = getattr(TG_LOCAL, 'session', None)
            if session is None:
                session = _requests.Session()
                TG_LOCAL.session = session
            payload = {}
            for k, v in (params or {}).items():
                payload[k] = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
            resp = session.post(url, data=payload, timeout=(5, timeout))
            try:
                return resp.json()
            except Exception:
                return {'ok': False, 'raw': (resp.text or '')[:300], 'http_status': resp.status_code}
        except Exception as e:
            # Exception strings can contain the bot URL; never write the token to logs.
            return {'ok': False, 'error': type(e).__name__}
    # Fallback for a fresh install without requests.
    cmd = ['curl', '-s', '--max-time', str(timeout), '-X', 'POST', url]
    for k, v in (params or {}).items():
        if isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        cmd += ['--data-urlencode', '%s=%s' % (k, v)]
    p = subprocess.run(cmd, capture_output=True, text=True)
    try:
        return json.loads(p.stdout)
    except Exception:
        return {'ok': False, 'raw': (p.stdout or '')[:300]}


def _esc(value):
    return html_lib.escape(str(value or ''), quote=False)


def x_handle_link(handle):
    """Render an X handle as a visible x.com URL.

    A bare Telegram '@name' becomes a t.me link even when it is meant to be
    an X account. Show the full URL instead of a blue anchor so the target is
    visible and consistent everywhere.
    """
    h = str(handle or '').strip().lstrip('@')
    if not h:
        return ''
    return _esc('https://x.com/' + h)


def priority_label(value):
    """Readable 0-10 priority tier for cards (None for old unscored rows)."""
    if value is None:
        return ''
    try:
        p = max(0, min(10, int(value)))
    except Exception:
        return ''
    if p >= 9:
        return '🔴 <b>S %d/10</b>' % p
    if p >= 7:
        return '🟠 <b>A %d/10</b>' % p
    if p >= 5:
        return '🟡 <b>B %d/10</b>' % p
    if p >= 3:
        return '⚪ <b>C %d/10</b>' % p
    return '⚫ <b>D %d/10</b>' % p


def focus_keywords():
    """重点关键词列表（配置 focus_keywords，可放多个）。"""
    raw = CFG.get('focus_keywords') or []
    if isinstance(raw, str):
        raw = re.split(r'[,\s]+', raw)
    out = []
    for k in raw:
        s = str(k).strip()
        if s and s.lower() not in [x.lower() for x in out]:
            out.append(s)
    return out


def focus_hits(identity, text=''):
    """匹配重点关键词：项目名/账号/链按词首，推文正文按词首（不误中 think/link）。"""
    kws = focus_keywords()
    if not kws:
        return []
    ident = str(identity or '')
    toks = re.findall(r'[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|\d+', ident)
    tokens = [t.lower() for t in toks] + [ident.lower()]
    low_text = str(text or '').lower()
    hits = []
    for kw in kws:
        k = kw.lower()
        matched = any(tok.startswith(k) for tok in tokens if tok)
        if not matched and k:
            matched = bool(re.search(r'(?<![a-z0-9])' + re.escape(k), low_text))
        if matched:
            hits.append(kw)
    return hits


def focus_banner(keywords):
    label = ' / '.join(dict.fromkeys(str(k).upper() for k in keywords))
    return '🔴🔴 <b>重点关键词：%s</b> 🔴🔴' % _esc(label)


def focus_marker(keywords):
    label = ' / '.join(dict.fromkeys(str(k).upper() for k in keywords))
    return '🔴 <b>%s 重点</b>' % _esc(label)


def _focus_word_list(cfg=None):
    raw = (cfg if cfg is not None else CFG).get('focus_keywords') or []
    if isinstance(raw, str):
        raw = re.split(r'[,\s]+', raw)
    out = []
    for k in raw:
        s = str(k).strip()
        if s and s.lower() not in [x.lower() for x in out]:
            out.append(s)
    return out


def save_cfg_file(cfg):
    tmp = CFG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG_PATH)
    try:
        os.chmod(CFG_PATH, 0o600)
    except Exception:
        pass


def add_focus_keyword(word):
    word = ' '.join(str(word or '').split()).strip()
    if not word:
        return '用法：/focus add <关键词>'
    if len(word) > 40:
        return '优先关键词太长（最多 40 字符）'
    try:
        cfg = load_cfg_file()
        words = _focus_word_list(cfg)
        if any(w.lower() == word.lower() for w in words):
            return '优先关键词已存在：「%s」' % word
        words.append(word)
        cfg['focus_keywords'] = words
        save_cfg_file(cfg)
        CFG['focus_keywords'] = words
        return '✅ 已添加优先关键词：「%s」\n当前：%s' % (word, ' / '.join(words))
    except Exception as e:
        return '添加优先关键词失败：%s' % str(e)[:120]


def remove_focus_keyword(word):
    word = ' '.join(str(word or '').split()).strip()
    if not word:
        return '用法：/focus del <关键词>'
    try:
        cfg = load_cfg_file()
        words = _focus_word_list(cfg)
        idx = next((i for i, w in enumerate(words) if w.lower() == word.lower()), None)
        if idx is None:
            return '未找到优先关键词：「%s」\n当前：%s' % (word, ' / '.join(words) or '（无）')
        removed = words.pop(idx)
        cfg['focus_keywords'] = words
        save_cfg_file(cfg)
        CFG['focus_keywords'] = words
        return '🗑 已删除优先关键词：「%s」\n当前：%s' % (removed, ' / '.join(words) or '（无）')
    except Exception as e:
        return '删除优先关键词失败：%s' % str(e)[:120]


def follow_link(handle, con=None):
    """总结里的一键关注：蓝色链接打开 bot 的 /start watch_<handle>。"""
    h = str(handle or '').strip().lstrip('@')
    if not h:
        return ''
    if con is not None:
        try:
            row = con.execute(
                "SELECT status FROM watchlist WHERE lower(handle)=lower(?) LIMIT 1", (h,)).fetchone()
            if row and row['status'] == 'active':
                return '<i>✅ 已关注</i>'
        except Exception:
            pass
    url = 'https://t.me/%s?start=watch_%s' % (BOT_USERNAME, urllib.parse.quote(h, safe=''))
    return '<a href="%s">➕ 关注</a>' % html_lib.escape(url, quote=True)


def unfollow_link(watch_id):
    """关注列表用户名右侧的一键取消关注链接。"""
    url = 'https://t.me/%s?start=unfollow_%s' % (BOT_USERNAME, watch_id)
    return '<a href="%s">❌ 取消关注</a>' % html_lib.escape(url, quote=True)


def site_fingerprint(body):
    """官网内容指纹：过滤 Cloudflare 每次请求都会变的动态值，再折叠空白。"""
    def drop_cf(m):
        s = m.group(0)
        if '__CF$cv$params' in s or 'challenge-platform' in s or '_cf_chl_opt' in s:
            return ''
        return s
    text = re.sub(r'<script\b[^>]*>.*?</script>', drop_cf, body or '', flags=re.S | re.I)
    # Cloudflare email protection rewrites both the href hash and data-cfemail
    # on every response; these are the same email, not a site update.
    text = re.sub(r'(/cdn-cgi/l/email-protection#)[0-9a-fA-F]+', r'\1', text)
    text = re.sub(r'(data-cfemail=")[0-9a-fA-F]+(")', r'\1\2', text)
    # Cloudflare also injects a per-response /cdn-cgi/content?id=... token.
    text = re.sub(r'(/cdn-cgi/content\?id=)[^"\'<>\s]+', r'\1', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return hashlib.sha256(text.encode('utf-8', 'ignore')).hexdigest()


def notify(text, parse_mode=None, reply_markup=None, reply_to_message_id=None):
    payload = {'chat_id': TG_CHAT, 'text': text[:3500],
               'disable_web_page_preview': 'true'}
    if parse_mode:
        payload['parse_mode'] = parse_mode
    if reply_markup:
        payload['reply_markup'] = reply_markup
    if reply_to_message_id:
        payload['reply_to_message_id'] = int(reply_to_message_id)
    return tg_call('sendMessage', payload)


def split_text(text, limit=3500):
    """按行切成不超过 Telegram 单条上限的多段。"""
    parts = []
    buf = ''
    for line in (text or '').split('\n'):
        candidate = line if not buf else buf + '\n' + line
        if len(candidate) > limit and buf:
            parts.append(buf)
            buf = line
        else:
            buf = candidate
        while len(buf) > limit:
            parts.append(buf[:limit])
            buf = buf[limit:]
    if buf:
        parts.append(buf)
    return parts or ['']


def deepseek_usage_cost(resp):
    """DeepSeek usage cost in USD (deepseek-flash peak cache-miss rates)."""
    usage = (resp or {}).get('usage') or {}
    try:
        dcfg = CFG.get('deepseek') or {}
        price_in = float(dcfg.get('price_input_usd_per_million', 0.30))
        price_out = float(dcfg.get('price_output_usd_per_million', 1.20))
        return (float(usage.get('prompt_tokens') or 0) * price_in / 1e6 +
                float(usage.get('completion_tokens') or 0) * price_out / 1e6)
    except Exception:
        return 0.0


def deepseek_json(messages, max_tokens=1200, timeout=90, account=True):
    """OpenAI-compatible chat completions (DeepSeek by default)."""
    ai = CFG['deepseek']
    body = {
        'model': ai['model'],
        'messages': messages,
        'temperature': float(ai.get('temperature', 0.2)),
        'max_tokens': max_tokens,
        'stream': False,
    }
    if bool(ai.get('json_mode', True)):
        body['response_format'] = {'type': 'json_object'}
    thinking = ai.get('thinking')
    if thinking:
        body['thinking'] = {'type': thinking} if isinstance(thinking, str) else thinking
    tmp = os.path.join(tempfile.gettempdir(), 'xs-ds-%d-%d.json' % (os.getpid(), threading.get_ident()))
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(body, f, ensure_ascii=False)
    code, data = _curl_json(
        str(ai.get('api_base') or 'https://api.deepseek.com/chat/completions'),
        {'Authorization': 'Bearer ' + ai['api_key']},
        data_file=tmp, timeout=timeout)
    try:
        os.unlink(tmp)
    except Exception:
        pass
    if account and code == '200' and isinstance(data, dict):
        cost = deepseek_usage_cost(data)
        if cost > 0:
            try:
                ccon = connect()
                budget_add(ccon, ai=cost)
                ccon.close()
            except Exception:
                log('deepseek budget error: ' + traceback.format_exc()[:200])
    return code, data


# ---------- 预算 ----------
def budget_add(con, x=0.0, ai=0.0, calls=0, tweets=0):
    con.execute(
        'INSERT INTO budget(day,x_cost_usd,ai_cost_usd,calls,tweets) VALUES(?,?,?,?,?) '
        'ON CONFLICT(day) DO UPDATE SET x_cost_usd=x_cost_usd+excluded.x_cost_usd, ai_cost_usd=ai_cost_usd+excluded.ai_cost_usd, calls=calls+excluded.calls, tweets=tweets+excluded.tweets',
        (today_utc(), float(x), float(ai), int(calls), int(tweets)))
    con.commit()


def budget_row(con):
    row = con.execute('SELECT * FROM budget WHERE day=?', (today_utc(),)).fetchone()
    if not row:
        return {'x_cost_usd': 0.0, 'ai_cost_usd': 0.0, 'calls': 0, 'tweets': 0}
    return dict(row)


def cny_per_usd():
    """Legacy config value kept for backward compatibility; costs are already USD."""
    try:
        return float(CFG.get('budget', {}).get('cny_per_usd', 7.2) or 7.2)
    except Exception:
        return 7.2


def budget_month_totals(con, month):
    row = con.execute(
        'SELECT COALESCE(SUM(x_cost_usd),0) x, COALESCE(SUM(ai_cost_usd),0) ai '
        'FROM budget WHERE day LIKE ?', (month + '-%',)).fetchone()
    x = float(row['x'] or 0)
    ai = float(row['ai'] or 0)  # already USD (deepseek-flash peak USD pricing)
    return x, ai, x + ai


def budget_ok(con):
    bg = CFG['budget']
    if not bool(bg.get('enabled', True)):
        return True
    b = budget_row(con)
    day_usd = float(b['x_cost_usd']) + float(b['ai_cost_usd'])
    if bool(bg.get('daily_enabled', True)) and day_usd >= float(bg['daily_usd']):
        return False
    if not bool(bg.get('monthly_enabled', True)):
        return True
    month = datetime.now(UTC).strftime('%Y-%m')
    _, _, month_usd = budget_month_totals(con, month)
    return month_usd < float(bg['monthly_usd'])


def check_alerts(con):
    """预算 80% / 余额 <50 万 credits 的 TG 提醒（同类每天只发一次）。"""
    budget_enabled = bool(CFG['budget'].get('enabled', True))
    daily_enabled = budget_enabled and bool(CFG['budget'].get('daily_enabled', True))
    monthly_enabled = budget_enabled and bool(CFG['budget'].get('monthly_enabled', True))
    b = budget_row(con)
    day_spend = float(b['x_cost_usd']) + float(b['ai_cost_usd'])
    daily = float(CFG['budget']['daily_usd'])
    monthly = float(CFG['budget']['monthly_usd'])
    if daily_enabled and daily > 0 and day_spend >= daily * 0.8:
        key = 'alert:budget:day:' + today_utc()
        if get_setting(con, key, '') != '1':
            notify('⚠️ 预算提醒：今日已用约 $%.2f / $%.2f（USD）' % (day_spend, daily))
            set_setting(con, key, '1')
    month = datetime.now(UTC).strftime('%Y-%m')
    _, _, month_spend = budget_month_totals(con, month)
    if monthly_enabled and monthly > 0 and month_spend >= monthly * 0.8:
        key = 'alert:budget:month:' + month
        if get_setting(con, key, '') != '1':
            notify('⚠️ 月预算提醒：本月已用约 $%.2f / $%.2f（USD）' % (month_spend, monthly))
            set_setting(con, key, '1')
    last = float(get_setting(con, 'balance_checked_at', '0') or 0)
    if time.time() - last > 6 * 3600:
        set_setting(con, 'balance_checked_at', str(int(time.time())))
        code, data = tw_balance()
        if _provider() == 'twexapi':
            if code == '200' and data:
                total = int(data.get('data') or data.get('balance') or 0)
                if total < int(CFG.get('twexapi_low_credits', 2000)):
                    key = 'alert:balance:twexapi:' + today_utc()
                    if get_setting(con, key, '') != '1':
                        notify('⚠️ TwexAPI 余额低：%d credits，请充值' % total)
                        set_setting(con, key, '1')
        elif _provider() == 'tweetapi':
            if code == '200' and data:
                total = int((data.get('data') or {}).get('availableUnits') or 0)
                if total < int(CFG.get('tweetapi_low_units', 10)):
                    key = 'alert:balance:tweetapi:' + today_utc()
                    if get_setting(con, key, '') != '1':
                        notify('⚠️ TweetAPI 余额低：%d units，请充值' % total)
                        set_setting(con, key, '1')
        elif code == '200' and data:
            total = int(data.get('recharge_credits', 0)) + int(data.get('total_bonus_credits', 0))
            if total < 500000:
                key = 'alert:balance:' + today_utc()
                if get_setting(con, key, '') != '1':
                    notify('⚠️ TwitterAPI 余额低：%d credits（约 $%.1f），请充值' % (total, total / 100000))
                    set_setting(con, key, '1')


def paused(con):
    return get_setting(con, 'paused', '0') == '1'


# ---------- 采集 ----------
def collect_query(q):
    """采集单条查询：since_id 增量拉取、去重入库、更新 query_state 和预算。"""
    con = connect()
    row = con.execute('SELECT * FROM query_state WHERE query_id=?', (q['id'],)).fetchone()
    last_id = row['last_max_id'] if row else None
    if last_id:
        query = q['query'] + ' since_id:' + str(last_id)
    else:
        query = q['query'] + ' since_time:%d' % (
            int(time.time()) - int(q.get('initial_lookback_sec') or 3600))
    cursor = ''
    tweets = []
    page_counts = []
    pages = 0
    capped = False
    complete = False
    while pages < 20:
        code, data = tw_search(query, cursor)
        if code != '200' or not data:
            break
        batch = data.get('tweets') or []
        tweets.extend(batch)
        page_counts.append(len(batch))
        pages += 1
        if not data.get('has_next_page'):
            complete = True
            break
        cursor = data.get('next_cursor') or ''
        if not cursor:
            break
        time.sleep(0.6)
    capped = bool(not complete and pages >= 20)

    seen = {}
    for t in tweets:
        seen[str(t.get('id'))] = t
    tweets = list(seen.values())
    new = 0
    for t in tweets:
        a = t.get('author') or {}
        metrics = {k: t.get(k) for k in ('retweetCount', 'replyCount', 'likeCount', 'quoteCount', 'viewCount', 'bookmarkCount')}
        cur = con.execute(
            'INSERT OR IGNORE INTO tweets (id,created_at,author,author_id,followers,blue,text,url,lang,metrics_json,raw_json,matched_terms,first_seen) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (str(t.get('id')), t.get('createdAt'), a.get('userName'), str(a.get('id')), a.get('followers'),
             1 if a.get('isBlueVerified') else 0, t.get('text'), t.get('url'), t.get('lang'),
             json.dumps(metrics, ensure_ascii=False), None, q['id'], now_iso()))
        new += cur.rowcount
    if _provider() == 'tweetapi':
        xcost = pages * float(CFG.get('tweetapi_unit_usd') or 0.00017)
    else:
        credits = sum(max(15, 15 * n) for n in page_counts)
        xcost = credits / 100000.0
    budget_add(con, x=xcost, calls=pages, tweets=len(tweets))
    ids = [int(t['id']) for t in tweets if str(t.get('id', '')).isdigit()]
    if complete and ids:
        con.execute(
            'INSERT INTO query_state(query_id,last_max_id,last_run_at,last_status) VALUES(?,?,?,?) '
            'ON CONFLICT(query_id) DO UPDATE SET last_max_id=excluded.last_max_id,last_run_at=excluded.last_run_at,last_status=excluded.last_status',
            (q['id'], str(max(ids)), now_iso(), 'ok'))
        con.commit()
    else:
        # A failed/truncated page must not advance since_id: unseen older pages
        # would otherwise fall below the new high-water mark forever.
        status = 'empty' if complete else 'partial'
        con.execute(
            'INSERT INTO query_state(query_id,last_run_at,last_status) VALUES(?,?,?) '
            'ON CONFLICT(query_id) DO UPDATE SET last_run_at=excluded.last_run_at,last_status=excluded.last_status',
            (q['id'], now_iso(), status))
        con.commit()
    con.close()
    log('collect %s tweets=%d new=%d pages=%d capped=%s complete=%s' % (
        q['id'], len(tweets), new, pages, capped, complete))
    beat('collect_' + q['id'], tweets=len(tweets), new=new, pages=pages, complete=complete)
    return {'id': q['id'], 'tweets': len(tweets), 'new': new, 'pages': pages,
            'capped': capped, 'complete': complete}


# ---------- AI 判读 ----------
SYS_PROMPT = (
    '你是加密货币项目信号分析器。判断每条推文是否包含有价值的新项目/发币/老项目更新信息。'
    '类别只能是 new_project, token_launch, kol_launch, project_update, alpha, noise。'
    'stars 为 1-5 的整数信号强度；reason 用不超过30个汉字写理由；没有把握的字段留空字符串，不要编造。'
    'project_handle 只填项目官方 X 账号；不要把推文作者（KOL）当成项目号，作者就是官方时才填作者；不确定留空。'
    'tags 从以下选 0-3 个：launchpad(发射台/新发行机制)、new_mechanism(新机制/新产品/新技术)、'
    'backed(有VC/机构/知名团队/审计/大所背书)、official(官方发布)、audit(已审计)、meme(纯meme/喊单)、'
    'preview(AMA/空泛预告/coming soon)、premint(可准备/预mint)、earlymint(早期mint/已上线免费mint)。'
    '判断的是这条推文带来的“新增信息”，不是它描述的机制本身是否新。'
    'KOL/第三方的复盘、解释、汇总、辟谣、澄清、旧闻重发，即使提到新机制，也不得仅因此加 new_mechanism，'
    '也不得给 priority_stars>=7；通常 priority 3-4，只有同时给出此前未公开的新时间、新入口、新规则或新增可做动作时，才可到 5-6。'
    'new_mechanism 仅用于本条推文首次披露该机制或提供此前未公开的实质新机制信息；单纯转述已有机制不用 new_mechanism。'
    'official 仅用于推文作者就是项目官方账号（project_handle）时；第三方解读官方内容不得加 official。'
    '4-5 星优先给 launchpad/new_mechanism/backed 且有具体信息；纯 meme/喊单 <=2 星。'
    'AMA/space/预告/coming soon/upcoming 且没有 live/mainnet/launched/doors open 的，stars<=2，'
    '即使出现 launchpad 字样；tags 加 preview。但免费/付费 mint 有机制、官方或关注度正面信号的除外。'
    '但官方项目在 Flap 等已知平台、明确是 mint/launch 且尚未开放的，是“可准备机会”，不要按普通预告压到2星：'
    '有合约/工厂/机制细节给4星，信息较粗给3星，tags 加 launchpad 和 premint。'
    '免费 mint 项目重点判断机制和项目背景：新机制/新产品、官方/创始人可验证、官网/团队/背书、粉丝数或互动不错，'
    '只要任一正面信号成立，就给4星并 tag earlymint；即使没写项目名/CA、时间未定或还在预告，也不要压到2星。'
    '付费 mint 项目如果账号/互动不错，同时有官方/新机制/背书，也给4星并 tag earlymint。'
    '价格播报、涨幅、聪明钱、insider gem、TG link in bio、spotted at、migration ping、peak mc、deep dive 这类喊单/行情机器人内容，'
    '一律 category=noise、stars<=2；只有官方项目方/创始人/文档可验证的新项目、TGE、主网上线才给 4-5 星。'
    '另外必须独立判断“现在还能不能参与并有机会赚钱”，不要用新闻价值代替机会价值：'
    'opportunity_stars 为 0-5 整数：0=已发币很久/纯新闻/行情/广告/重复喊单/无任何新机会；'
    '1=只能二级投机或只持有旧币；2=提到空投/积分/mint/活动但无官方可核验、无具体日期/规则，或需要高本金高风险；'
    '3=官方可核验、仍有明确可做动作但收益/资格不确定；4=官方明确、日期/规则具体、参与窗口仍在且成本可控；5=极少见的强公开机会。'
    '说不清“读者下一步具体做什么”的 opportunity_stars 必须≤2；未官方的 rumor/insider/链接喊单必须≤1；'
    '已经上线代币的常规更新、持币奖励、价格分析、挖矿周报最多 1；空泛的 coming soon/AMA/预告最多 1。'
    'opportunity_type 只能是 airdrop, points, pre_tge, mint, event, trade, none 之一；'
    'action 不超 25 个汉字，写现在就能做的具体动作（如“运行Beacon 72小时赚Fragments”），没有就空字符串；'
    'action_deadline 只写官方明确日期 YYYY-MM-DD，不确定就空字符串。'
    '还要独立给 priority_stars（0-10 整数，衡量“现在多值得优先看一眼”，不是稳赚概率）：'
    '9-10=新玩法/新机制 + 免费或极低成本 + 现在能试/能打/入口明确 + 早期信息差，哪怕没融资、没粉丝也要给；'
    '7-8=同样新颖且免费/低成本，但只是 rehearsal/预告/等开放，或规则还缺；'
    '5-6=有具体信息/机制或背景，但不够新、需本金或已进入普通阶段；'
    '3-4=旧项目/已发币的常规更新、普通公告或新闻、没有新机会；1-2=纯喊单/传闻/广告/重复/无机制。'
    '不要因粉丝少、没背书或账号新而降低 priority_stars；背景只放 certainty_stars（0-5）：'
    '0=无背书/新号/信息无法验证，1=低，2=普通，3=官方可核验/有长期记录，4=有机构/审计，5=强背书/大所/已审计且长期。'
    '只输出 JSON：{"items":[{"id":"推文id","relevant":true,"category":"new_project","stars":4,'
    '"confidence":0.8,"reason":"...","project_name":"","project_handle":"","ca":"","chain":"",'
    '"red_flags":[],"tags":["launchpad","backed"],"opportunity_stars":3,"opportunity_type":"points",'
    '"action":"运行Beacon 72小时赚Fragments","action_deadline":"",'
    '"priority_stars":8,"certainty_stars":2}]}'
)

SHILL_PATTERNS = (
    'insider gem', 'tg link in bio', 'spotted at', 'migration ping', 'smart money',
    'peak mc', 'deep dive', 'liq: $', 'vol: $', 'another 2x', 'that\'s a 2x',
)


def upsert_project(con, name, handle, ca, chain, confidence, tweet_id, url, text):
    """按 CA / handle / name 合并项目实体，并把本条推文挂到 signals。"""
    row = None
    if ca:
        row = con.execute('SELECT id FROM projects WHERE lower(ca)=lower(?)', (ca,)).fetchone()
    if not row and handle:
        row = con.execute('SELECT id FROM projects WHERE lower(handle)=lower(?)', (handle,)).fetchone()
    if not row and name:
        row = con.execute('SELECT id FROM projects WHERE lower(name)=lower(?)', (name,)).fetchone()
    if row:
        pid = row['id']
        con.execute(
            "UPDATE projects SET last_update=?, confidence=MAX(COALESCE(confidence,0),?), "
            "handle=CASE WHEN COALESCE(handle,'')='' THEN ? ELSE handle END, "
            "name=CASE WHEN COALESCE(name,'')='' THEN ? ELSE name END, "
            "ca=CASE WHEN COALESCE(ca,'')='' THEN ? ELSE ca END WHERE id=?",
            (now_iso(), float(confidence or 0), handle or '', name or '', ca or '', pid))
    else:
        cur = con.execute(
            'INSERT INTO projects(name,handle,ca,chain,stage,confidence,first_seen,last_update) VALUES(?,?,?,?,?,?,?,?)',
            (name or '', handle or '', ca or '', chain or '', 'signal', float(confidence or 0), now_iso(), now_iso()))
        pid = cur.lastrowid
    ex = con.execute('SELECT id FROM signals WHERE project_id=? AND tweet_id=?', (pid, tweet_id)).fetchone()
    if not ex:
        con.execute('INSERT INTO signals(project_id,tweet_id,source,url,text,seen_at) VALUES(?,?,?,?,?,?)',
                    (pid, tweet_id, 'x', url or '', (text or '')[:500], now_iso()))
    return pid


def canonical_project_handle(con, pid, fallback=''):
    """取项目最常见/最近的项目号，避免把 KOL 作者当成项目号。"""
    if not pid:
        return fallback or ''
    row = con.execute(
        "SELECT project_handle, COUNT(*) c, MAX(created_at) m FROM judgments "
        "WHERE project_id=? AND project_handle IS NOT NULL AND project_handle<>'' "
        "GROUP BY project_handle ORDER BY c DESC, m DESC LIMIT 1", (pid,)).fetchone()
    if row and row['project_handle']:
        return row['project_handle']
    row = con.execute('SELECT handle FROM projects WHERE id=?', (pid,)).fetchone()
    return (row['handle'] if row and row['handle'] else fallback or '')


def judge_batch(con, rows):
    """一批（10 条）推文交给 deepseek-flash 判读，写 judgments + 项目实体。"""
    data = []
    for r in rows:
        try:
            metrics = json.loads(r['metrics_json'] or '{}')
        except Exception:
            metrics = {}
        data.append({
            'id': r['id'], 'author': r['author'], 'followers': r['followers'], 'blue': bool(r['blue']),
            'metrics': {k: metrics.get(k) for k in ('likeCount', 'retweetCount', 'replyCount', 'viewCount')},
            'text': (r['text'] or '')[:600], 'created_at': r['created_at'],
        })
    parsed = None
    it = ot = 0
    cost = 0.0
    for attempt in range(2):
        code, resp = deepseek_json([
            {'role': 'system', 'content': SYS_PROMPT},
            {'role': 'user', 'content': '推文列表：' + json.dumps(data, ensure_ascii=False)},
        ], max_tokens=1600, account=False)
        if code != '200' or not resp:
            log('judge API fail code=%s attempt=%d' % (code, attempt + 1))
            if attempt == 0:
                time.sleep(1)
                continue
            break
        usage = resp.get('usage') or {}
        it = usage.get('prompt_tokens', 0)
        ot = usage.get('completion_tokens', 0)
        cost += it * 0.30 / 1e6 + ot * 1.20 / 1e6  # 峰值价，取上界；重试也计费
        try:
            content = resp['choices'][0]['message']['content']
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                raise ValueError('not a JSON object')
            break
        except Exception:
            log('judge parse fail attempt=%d: %.200s' % (attempt + 1, str(resp)[:200]))
            if attempt == 0:
                time.sleep(1)
    if parsed is None:
        if cost:
            budget_add(con, ai=cost)
        # Stop a permanently malformed response from burning tokens every 10s
        # and starving the oldest batch. Keep a visible marker for later rejudge.
        for r in rows:
            con.execute(
                'INSERT OR REPLACE INTO judgments(tweet_id,relevant,category,stars,confidence,reason,tags,model,tokens_in,tokens_out,cost_usd,created_at,ai_stars) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (str(r['id']), 0, 'noise', 1, 0.0, 'AI判读失败（JSON格式错误）', '["judge_error"]',
                 CFG['deepseek']['model'], int(it / max(1, len(rows))), int(ot / max(1, len(rows))),
                 cost / max(1, len(rows)), now_iso(), 1))
        con.commit()
        log('judge gave up after 2 parse failures, rows=%d marked judge_error' % len(rows))
        return 0
    items = parsed.get('items') or []
    by_id = {str(x.get('id')): x for x in items}
    done = 0
    for r in rows:
        x = by_id.get(str(r['id']))
        if not x:
            con.execute(
                'INSERT OR REPLACE INTO judgments(tweet_id,relevant,category,stars,confidence,reason,project_name,project_handle,ca,chain,red_flags,tags,model,tokens_in,tokens_out,cost_usd,created_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (str(r['id']), 0, 'noise', 1, 0.0, 'AI未返回该条', '', '', '', '', '[]', '[]',
                 CFG['deepseek']['model'], 0, 0, 0.0, now_iso()))
            continue
        stars = max(1, min(5, int(x.get('stars') or 1)))
        cat = x.get('category') or 'noise'
        if cat not in CAT:
            cat = 'noise'
        ca = (x.get('ca') or '').strip()
        if not ca:
            m = re.search(r'0x[a-fA-F0-9]{40}', r['text'] or '')
            if m:
                ca = m.group(0)
        low = (r['text'] or '').lower()
        if any(p in low for p in SHILL_PATTERNS):
            stars = min(stars, 2)
            cat = 'noise'
            relevant = 0
        else:
            relevant = 1 if x.get('relevant') else 0
        try:
            opp = int(x.get('opportunity_stars') or 0)
        except Exception:
            opp = 0
        opp = max(0, min(5, opp))
        optype = str(x.get('opportunity_type') or 'none').strip().lower()
        if optype not in ('airdrop', 'points', 'pre_tge', 'mint', 'event', 'trade', 'none'):
            optype = 'none'
        action = str(x.get('action') or '').strip()[:120]
        adeadline = str(x.get('action_deadline') or '').strip()[:24]
        if (not relevant) or cat == 'noise':
            opp = 0
        if opp >= 3 and not action:
            opp = 2
        try:
            priority = int(x.get('priority_stars')) if x.get('priority_stars') is not None else None
        except Exception:
            priority = None
        if priority is not None:
            priority = max(0, min(10, priority))
        try:
            certainty = int(x.get('certainty_stars')) if x.get('certainty_stars') is not None else None
        except Exception:
            certainty = None
        if certainty is not None:
            certainty = max(0, min(5, certainty))
        if ((not relevant) or cat == 'noise') and priority is not None:
            priority = min(priority, 2)
        tags = x.get('tags') or []
        if not isinstance(tags, list):
            tags = []
        tags = [str(t)[:24] for t in tags][:4]
        live_word = bool(re.search(r'\blive\b', low)) and not bool(re.search(r'\b(ama|space|discussion|stream)\b', low))
        live_cn = any(k in low for k in ('已上线', '已开放', '现已上线', '已开启', '已开mint', 'mint已开', '已开 mint'))
        liveish = ('launched' in low or 'doors open' in low or 'now open' in low or 'now trading' in low
                   or live_word or live_cn
                   or ('mainnet' in low and any(k in low for k in ('live', 'launched', 'doors open'))))
        prepish = False
        if (not liveish) and not re.search(r'\b(ama|space|discussion|stream)\b', low):
            if any(k in low for k in ('flapdotsh', 'flap.sh', 'flap mini')) and re.search(r'\bmint\b', low):
                prepish = True
        previewish = (not liveish) and (not prepish) and (
            bool(re.search(r'\b(ama|upcoming|coming soon|soon|space|join us|preview|discuss\w*|see you there)\b', low))
            or any(k in low for k in ('预告', '即将')))
        free_mint = bool(re.search(r'\bfree\s*mint(?:ing)?\b', low)) or any(
            k in low for k in ('免费mint', '免费 mint', '免费铸造', '免费领取'))
        try:
            metrics = json.loads(r['metrics_json'] or '{}')
        except Exception:
            metrics = {}
        followers = int(r['followers'] or 0)
        likes = int(metrics.get('likeCount') or 0)
        rts = int(metrics.get('retweetCount') or 0)
        views = int(metrics.get('viewCount') or 0)
        officialish = ('official' in tags) or ('官方' in low)
        newmech = ('new_mechanism' in tags) or ('新机制' in low) or ('新产品' in low)
        backedish = ('backed' in tags) or ('audit' in tags) or ('背书' in low) or ('审计' in low)
        account_good = bool(r['blue']) or followers >= 3000 or likes >= 20 or rts >= 5 or views >= 1000
        mint_word = free_mint or bool(re.search(r'\bmint(?:ing)?\b', low)) or any(
            k in low for k in ('铸造', '打新'))
        earlymint = (
            (free_mint and (officialish or newmech or backedish or account_good))
            or (mint_word and not free_mint and account_good and (officialish or newmech or backedish))
        )
        if prepish:
            stars = max(stars, 4)
            relevant = 1
            for t in ('launchpad', 'premint'):
                if t not in tags:
                    tags.append(t)
            tags = [t for t in tags if t != 'preview'][:4]
        elif previewish:
            stars = min(stars, 2)
            tags = tags[:3]
            if 'preview' not in tags:
                tags.append('preview')
        if earlymint:
            stars = max(stars, 4)
            relevant = 1
            tags = (['earlymint'] + [t for t in tags if t not in ('preview', 'earlymint')])[:4]
        # 发射台/主网正式 live 属于强信号，即使推文很短也抬到 4 星
        if ('launchpad' in low or 'launch pad' in low) and liveish:
            stars = max(stars, 4)
            if 'launchpad' not in tags:
                tags.append('launchpad')
        if 'mainnet' in low and any(k in low for k in ('live', 'launched', 'doors open', 'now open')):
            stars = max(stars, 4)
        if (('launchpad' in low or 'launch pad' in low) and not previewish):
            stars = max(stars, 3)
            if 'launchpad' not in tags:
                tags.append('launchpad')
        tags = tags[:4]
        pname = (x.get('project_name') or '').strip()
        phandle = (x.get('project_handle') or '').lstrip('@')
        pid = None
        if relevant and (pname or phandle or ca):
            try:
                pid = upsert_project(con, pname, phandle, ca, x.get('chain') or '',
                                     float(x.get('confidence') or 0),
                                     str(r['id']), r['url'], r['text'])
            except Exception:
                log('upsert project fail: ' + traceback.format_exc()[:200])
                pid = None
        prior = 0
        if pid:
            prow = con.execute('SELECT MAX(stars) m FROM judgments WHERE project_id=?', (pid,)).fetchone()
            prior = int(prow['m'] or 0)
        display_stars = max(stars, prior)
        con.execute(
            'INSERT OR REPLACE INTO judgments(tweet_id,relevant,category,stars,ai_stars,confidence,reason,project_name,project_handle,ca,chain,red_flags,tags,project_id,model,tokens_in,tokens_out,cost_usd,created_at,opportunity_stars,opportunity_type,action,action_deadline,priority_stars,certainty_stars) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (str(r['id']), relevant, cat, display_stars, stars, float(x.get('confidence') or 0),
             (x.get('reason') or '')[:160], pname, phandle,
             ca, x.get('chain') or '', json.dumps(x.get('red_flags') or [], ensure_ascii=False),
             json.dumps(tags, ensure_ascii=False), pid,
             CFG['deepseek']['model'], int(it / max(1, len(rows))), int(ot / max(1, len(rows))),
              cost / max(1, len(rows)), now_iso(), opp, optype, action, adeadline, priority, certainty))
        if pid and display_stars > prior:
            con.execute('UPDATE judgments SET stars=? WHERE project_id=?', (display_stars, pid))
        done += 1
    con.commit()
    budget_add(con, ai=cost)
    log('judge rows=%d done=%d in=%d out=%d cost=$%.6f' % (len(rows), done, it, ot, cost))
    beat('judge', rows=len(rows), done=done, cost=cost)
    return done


def judge_pending(limit=30):
    con = connect()
    if paused(con):
        con.close()
        return 0
    if not budget_ok(con):
        con.close()
        log('budget exceeded, skip judge')
        return 0
    rows = con.execute(
        'SELECT t.* FROM tweets t LEFT JOIN judgments j ON j.tweet_id=t.id '
        'WHERE j.tweet_id IS NULL AND lower(t.author) NOT IN (SELECT author FROM blocked_users) '
        'ORDER BY t.first_seen ASC LIMIT ?', (limit,)).fetchall()
    total = 0
    for i in range(0, len(rows), 10):
        total += judge_batch(con, rows[i:i + 10])
        time.sleep(0.5)
    con.close()
    return total


KEYWORD_SYS = (
    '你是 X 搜索关键词优化助手。用户给你一条“本该扫到但没扫到”的推文和现有查询。'
    '请提出 3-5 个能搜到同类项目的英文搜索短语（短语本身带双引号），避免 too broad 的词。'
    '只输出 JSON：{"items":[{"phrase":"\\"stealth launch\\"","reason":"不超过20个汉字"}]}'
)


def propose_keywords(tweet_text, queries):
    qs = '\n'.join('%s: %s' % (q['id'], q['query']) for q in queries if q.get('enabled'))
    code, resp = deepseek_json([
        {'role': 'system', 'content': KEYWORD_SYS},
        {'role': 'user', 'content': '现有查询：\n%s\n\n漏掉的推文：\n%s' % (qs, (tweet_text or '')[:800])},
    ], max_tokens=700)
    if code != '200' or not resp:
        return []
    try:
        items = json.loads(resp['choices'][0]['message']['content']).get('items') or []
    except Exception:
        return []
    out = []
    for x in items:
        p = (x.get('phrase') or '').strip()
        if not p or len(p) > 80:
            continue
        out.append((p, (x.get('reason') or '')[:80]))
    return out


def add_keyword_candidate(con, phrase, source, reason):
    row = con.execute('SELECT id FROM keywords WHERE query=? AND enabled IN (0,1)', (phrase,)).fetchone()
    if row:
        return row['id'], False
    cur = con.execute(
        'INSERT INTO keywords(query,enabled,source,added_at,stats_json) VALUES(?,?,?,?,?)',
        (phrase, 0, source, now_iso(), json.dumps({'reason': reason}, ensure_ascii=False)))
    con.commit()
    return cur.lastrowid, True


def activate_keyword(con, kid):
    row = con.execute('SELECT * FROM keywords WHERE id=?', (kid,)).fetchone()
    if not row:
        return '找不到该关键词 #%s' % kid
    if row['enabled'] == 1:
        return '关键词 #%s 已经是启用状态' % kid
    phrase = row['query']
    cfg = load_cfg_file()
    phrases = cfg.get('dynamic_phrases') or []
    if phrase not in phrases:
        phrases.append(phrase)
    q = '(' + ' OR '.join(phrases) + ') filter:blue_verified -filter:replies -filter:retweets'
    if len(q) > 500:
        return '动态查询会超过 512 字符，先删掉一些旧词再加'
    cfg['dynamic_phrases'] = phrases
    q7 = next((x for x in cfg['queries'] if x.get('id') == 'Q7'), None)
    item = {'id': 'Q7', 'name': 'dynamic', 'interval_sec': 900, 'enabled': True, 'probe': True, 'query': q}
    if q7:
        q7.update(item)
    else:
        cfg['queries'].append(item)
    tmp = CFG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG_PATH)
    try:
        os.chmod(CFG_PATH, 0o600)
    except Exception:
        pass
    con.execute('UPDATE keywords SET enabled=1 WHERE id=?', (kid,))
    con.commit()
    return '已把「%s」加入 Q7 动态查询，下一轮采集生效' % phrase


def add_dynamic_keyword(con, phrase):
    phrase = re.sub(r'\s+', ' ', str(phrase or '')).strip()
    if not phrase:
        return '用法：/kw add <关键词或带双引号的短语>'
    if len(phrase) > 80:
        return '关键词太长（最多 80 字符）'
    kid, _new = add_keyword_candidate(con, phrase, 'manual', '手动添加')
    return activate_keyword(con, kid)


def keyword_overview_text(con):
    cfg = load_cfg_file()
    qs = cfg.get('queries') or []
    lines = ['🔑 关键词总览', '']
    lines.append('🔎 采集查询：%d 启用 / %d 总' % (sum(1 for q in qs if q.get('enabled')), len(qs)))
    for q in qs:
        lines.append('%s %s %s · %ss' % (
            '🟢' if q.get('enabled') else '⚪',
            q.get('id') or '?', q.get('name') or '', q.get('interval_sec') or '?'))
        lines.append('   ' + str(q.get('query') or '')[:120])
    dyn = cfg.get('dynamic_phrases') or []
    lines.append('')
    lines.append('🏷 普通关键词（Q7 动态组）：' + (' / '.join(str(x) for x in dyn) if dyn else '（无）'))
    focus = _focus_word_list(cfg)
    lines.append('🔴 优先关键词：' + (' / '.join(focus) if focus else '（无）'))
    counts = {int(r['enabled']): int(r['c']) for r in con.execute(
        'SELECT enabled, COUNT(*) c FROM keywords GROUP BY enabled').fetchall()}
    lines.append('候选词：待定 %d / 已启用 %d / 已拒绝 %d' % (
        counts.get(0, 0), counts.get(1, 0), counts.get(2, 0)))
    lines.append('')
    lines.append('普通添加：/kw add <词>　优先添加：/focus add <词>')
    lines.append('优先删除：/focus del <词>　候选词：/kw candidates')
    return '\n'.join(lines)


def keyword_report(con):
    stats = con.execute(
        'SELECT matched_terms, COUNT(*) c, SUM(blue) b FROM tweets GROUP BY matched_terms ORDER BY c DESC').fetchall()
    pushes = {r['matched_terms']: r['c'] for r in con.execute(
        'SELECT t.matched_terms, COUNT(*) c FROM pushes p JOIN tweets t ON t.id=p.tweet_id GROUP BY t.matched_terms')}
    lines = ['🔑 关键词报告 %s' % datetime.now(BJ).strftime('%m-%d %H:%M')]
    for s in stats:
        lines.append('%s 命中 %d 条 / 蓝V %d / 推送 %d' % (
            s['matched_terms'], s['c'], s['b'] or 0, pushes.get(s['matched_terms'], 0)))
    pend = con.execute('SELECT COUNT(*) c FROM keywords WHERE enabled=0').fetchone()['c']
    act = con.execute('SELECT COUNT(*) c FROM keywords WHERE enabled=1').fetchone()['c']
    lines.append('候选词 %d / 已启用 %d' % (pend, act))
    txt = '现有统计：' + '; '.join('%s 命中%d 推送%d' % (s['matched_terms'], s['c'], pushes.get(s['matched_terms'], 0)) for s in stats)
    code, resp = deepseek_json([
        {'role': 'system', 'content': '你是X关键词优化助手。根据统计给出最多3条可执行建议（新增/删除/收紧），只输出 JSON {"suggestions":["..."]}'},
        {'role': 'user', 'content': txt},
    ], max_tokens=500)
    sug = []
    if code == '200' and resp:
        try:
            sug = json.loads(resp['choices'][0]['message']['content']).get('suggestions') or []
        except Exception:
            sug = []
    if sug:
        lines.append('🤖 建议：')
        lines.extend('- ' + str(x)[:100] for x in sug[:3])
    notify('\n'.join(lines)[:3500])
    return len(lines)


# ---------- 推送 ----------
def push_text(j, t, seen_count=1, project_handle=None, project_name=None, followed=False):
    """生成 TG 项目卡片文本；有 CA 或发币类项目标注“已发币（早期机会较低）”。"""
    try:
        info_stars = int(j['ai_stars'] or j['stars'] or 1)
    except Exception:
        info_stars = int(j['stars'] or 1)
    stars = '⭐' * info_stars
    cat = CAT.get(j['category'], j['category'] or '')
    name = project_name or j['project_name'] or j['project_handle'] or j['author'] or ''
    lines = ['%s %s｜<b>%s</b>' % (stars, _esc(cat), _esc(name))]
    focus = focus_hits(
        ' '.join([str(name or ''), str(project_name or j['project_name'] or ''),
                  str(project_handle if project_handle is not None else (j['project_handle'] or '')),
                  str(j['chain'] or ''), str(j['ca'] or ''), str(j['author'] or '')]),
        t['text'] or '')
    if focus:
        lines.insert(0, focus_banner(focus))
    try:
        priority = j['priority_stars']
    except Exception:
        priority = None
    if priority is not None:
        lines.insert(0, '🧭 <b>优先度：</b>' + priority_label(priority))
        try:
            certainty = j['certainty_stars']
        except Exception:
            certainty = None
        if certainty is not None:
            lines.insert(1, '📚 <b>确定性：</b>%d/5' % int(certainty))
    if j['reason']:
        lines.append('🤖 <b>AI总结：%s</b>' % _esc(j['reason']))
    try:
        opp = int(j['opportunity_stars'] or 0)
    except Exception:
        opp = 0
    if opp:
        lines.append('💰 <b>机会分：</b>%d/5' % opp)
    if j['action']:
        lines.append('🛠 <b>可做：</b>' + _esc(str(j['action'])[:120]))
    if j['action_deadline']:
        lines.append('⏰ <b>截止：</b>' + _esc(str(j['action_deadline'])[:24]))
    if int(seen_count or 1) > 1:
        lines.append('🔁 项目第 %d 次出现' % int(seen_count))
    try:
        tags = json.loads(j['tags']) if j['tags'] else []
    except Exception:
        tags = []
    if tags:
        lines.append('🏷 <b>标签：</b>' + _esc(' · '.join(TAG_LABEL.get(t, t) for t in tags[:4])))
    if t['url']:
        lines.append('🔗 <b>推文：</b>%s' % _esc(t['url']))
    ph = project_handle if project_handle is not None else (j['project_handle'] or '')
    if ph:
        lines.append('🏷 <b>项目：</b>%s%s' % (
            x_handle_link(ph), '  ✅ 已关注' if followed else ''))
    if j['ca']:
        lines.append('⛓ <b>链：</b>%s｜<b>CA：</b><code>%s</code>' % (
            _esc(j['chain'] or '?'), _esc(j['ca'])))
    if ((j['ca'] or '') or j['category'] == 'token_launch') and 'earlymint' not in tags:
        lines.append('🪙 已发币（早期机会较低）')
    lines.append('<i>🕒 %s</i>' % _esc(fmt_time(t['created_at'])))
    return '\n'.join(lines)


def followed_project(con, author, handle, ca):
    """该推文作者/项目号/CA 是否在 active 关注列表里。"""
    for value in (handle, author):
        if value and con.execute(
                "SELECT 1 FROM watchlist WHERE status='active' AND handle IS NOT NULL AND lower(handle)=lower(?) LIMIT 1",
                (value,)).fetchone():
            return True
    if ca and con.execute(
            "SELECT 1 FROM watchlist WHERE status='active' AND ca IS NOT NULL AND lower(ca)=lower(?) LIMIT 1",
            (ca,)).fetchone():
        return True
    return False


def push_pending(limit=5, no_send=False):
    """把已判读、未推送、达到阈值的卡片发到 TG；同项目 24h 去重。"""
    con = connect()
    if paused(con):
        con.close()
        return 0
    min_stars = int(CFG['push']['min_stars'])
    now_utc = datetime.now(UTC)
    since24 = (now_utc - timedelta(hours=24)).isoformat()
    retry_since = (now_utc - timedelta(minutes=30)).isoformat()
    cond = 'j.stars>=?'
    if CFG['push'].get('three_star_if_specific', True):
        cond += (" OR (j.stars=3 AND j.reason NOT LIKE '%待验证%' AND j.reason NOT LIKE '%自称%' "
                 "AND j.reason NOT LIKE '%疑似%' AND j.reason NOT LIKE '%预告%' AND j.reason NOT LIKE '%AMA%' "
                 "AND j.reason NOT LIKE '%即将%' AND (j.tags IS NULL OR j.tags NOT LIKE '%preview%') AND (j.ca<>'' OR (j.project_handle<>'' AND "
                 "(lower(t.author)=lower(j.project_handle) AND j.category IN ('new_project','token_launch','project_update') "
                 "OR t.followers>=50000))))")
        cond += (" OR (j.stars=3 AND (j.tags LIKE '%launchpad%' OR j.tags LIKE '%new_mechanism%' "
                 "OR j.tags LIKE '%backed%') AND (j.tags IS NULL OR j.tags NOT LIKE '%preview%') "
                 "AND j.reason NOT LIKE '%预告%' AND j.reason NOT LIKE '%AMA%' AND j.reason NOT LIKE '%即将%')")
    if CFG['push'].get('followed_three_star', True):
        cond += (" OR (j.stars=3 AND ("
                 "lower(t.author) IN (SELECT lower(handle) FROM watchlist WHERE status='active' AND handle IS NOT NULL AND handle<>'') "
                 "OR (j.ca<>'' AND lower(j.ca) IN (SELECT lower(ca) FROM watchlist WHERE status='active' AND ca IS NOT NULL AND ca<>''))))")
    rows = con.execute(
        'SELECT j.*, t.url, t.author, t.text, t.created_at FROM judgments j '
        'JOIN tweets t ON t.id=j.tweet_id LEFT JOIN pushes p ON p.tweet_id=j.tweet_id '
        'WHERE (p.tweet_id IS NULL OR (p.status=\'fail\' AND COALESCE(p.attempts,0)<3 '
        'AND p.pushed_at>=?)) AND j.relevant=1 '
        'AND lower(t.author) NOT IN (SELECT author FROM blocked_users) AND (' + cond + ') '
        'ORDER BY j.created_at ASC LIMIT ?', (retry_since, min_stars, limit)).fetchall()
    sent = 0
    for r in rows:
        tid = str(r['tweet_id'])
        ca = (r['ca'] or '').strip()
        handle = (r['project_handle'] or '').strip()
        launched = bool(ca) or r['category'] == 'token_launch'
        followed = followed_project(con, r['author'], handle, ca)
        if launched and int(r['stars']) < int(CFG['push'].get('launched_min_stars', 4)) and not followed:
            # 3 星已发币：只入 digest/，不再推 TG
            con.execute('INSERT OR REPLACE INTO pushes(tweet_id,chat_id,message_id,pushed_at,status) VALUES(?,?,?,?,?)',
                        (tid, TG_CHAT, '', now_iso(), 'held-launched'))
            con.commit()
            continue
        name = (r['project_name'] or '').strip()
        author = (r['author'] or '').strip()
        if (ca or handle or name or author) and not (
                followed and int(r['ai_stars'] or r['stars']) == 3):
            dup = con.execute(
                "SELECT 1 FROM pushes p2 JOIN judgments j2 ON j2.tweet_id=p2.tweet_id "
                "JOIN tweets t2 ON t2.id=p2.tweet_id "
                "WHERE p2.pushed_at>=? AND p2.tweet_id<>? AND p2.status='ok' AND ("
                "(?<>'' AND lower(j2.ca)=?) OR "
                "(?<>'' AND lower(j2.project_handle)=?) OR "
                "(?='' AND ?='' AND ?<>'' AND lower(j2.project_name)=?) OR "
                "(?='' AND ?='' AND ?='' AND ?<>'' AND lower(t2.author)=?) OR "
                "(?>0 AND j2.project_id=?)"
                ") LIMIT 1",
                (since24, tid, ca, ca.lower(), handle, handle.lower(),
                 ca, handle, name, name.lower(),
                 ca, handle, name, author, author.lower(),
                 int(r['project_id'] or 0), int(r['project_id'] or 0))).fetchone()
            if dup:
                con.execute('INSERT OR REPLACE INTO pushes(tweet_id,chat_id,message_id,pushed_at,status) VALUES(?,?,?,?,?)',
                            (tid, TG_CHAT, '', now_iso(), 'dup'))
                con.commit()
                continue
        seen = 1
        if r['project_id']:
            srow = con.execute('SELECT COUNT(*) c FROM judgments WHERE project_id=?', (r['project_id'],)).fetchone()
            seen = int(srow['c'] or 1)
        project_handle = handle
        project_name = None
        if r['project_id']:
            try:
                project_handle = canonical_project_handle(con, r['project_id'], handle) or handle
            except Exception:
                project_handle = handle
            prow = con.execute('SELECT name FROM projects WHERE id=?', (r['project_id'],)).fetchone()
            if prow and prow['name']:
                project_name = prow['name']
        text = push_text(r, r, seen_count=seen, project_handle=project_handle, project_name=project_name,
                         followed=followed)
        kb_rows = [[
            {'text': '✅ 已关注' if followed else '⭐ 关注',
             'callback_data': ('f:' if followed else 'w:') + tid},
            {'text': '🚫 屏蔽', 'callback_data': 'i:' + tid},
        ]]
        if ca:
            kb_rows.append([{'text': '📋 复制 CA', 'copy_text': {'text': ca}}])
        kb = {'inline_keyboard': kb_rows}
        if no_send:
            print('--- DRY PUSH ---')
            print(text)
            sent += 1
            continue
        resp = tg_call('sendMessage', {
            'chat_id': TG_CHAT, 'text': text, 'reply_markup': kb,
            'parse_mode': 'HTML', 'disable_web_page_preview': 'true',
        })
        ok = bool(resp.get('ok'))
        mid = str((resp.get('result') or {}).get('message_id', '')) if ok else ''
        if ok:
            con.execute('INSERT OR REPLACE INTO pushes(tweet_id,chat_id,message_id,pushed_at,status) VALUES(?,?,?,?,?)',
                        (tid, TG_CHAT, mid, now_iso(), 'ok'))
        else:
            con.execute(
                'INSERT INTO pushes(tweet_id,chat_id,message_id,pushed_at,status,attempts) VALUES(?,?,?,?,?,1) '
                'ON CONFLICT(tweet_id) DO UPDATE SET chat_id=excluded.chat_id, message_id=excluded.message_id, '
                'pushed_at=excluded.pushed_at, status=\'fail\', '
                'attempts=COALESCE(pushes.attempts,0)+1',
                (tid, TG_CHAT, mid, now_iso(), 'fail'))
            log('push fail %s: %.200s' % (tid, str(resp)[:200]))
        con.commit()
        if ok:
            sent += 1
            time.sleep(float(CFG['push']['rate_limit_sec']))
        else:
            time.sleep(3)
    con.close()
    if sent or no_send:
        log('push sent=%d dry=%s' % (sent, no_send))
    beat('push', sent=sent)
    return sent


# ---------- 关注列表 ----------
def add_watch(con, arg, tweet_id=None, site=None):
    arg = (arg or '').strip()
    handle = ca = name = None
    website = site
    if tweet_id:
        j = con.execute('SELECT * FROM judgments WHERE tweet_id=?', (str(tweet_id),)).fetchone()
        if j:
            handle = j['project_handle'] or None
            ca = j['ca'] or None
            name = j['project_name'] or None
            if j['project_id']:
                h = canonical_project_handle(con, j['project_id'], handle or '')
                if h:
                    handle = h
    if not handle and not ca:
        if re.match(r'^0x[0-9a-fA-F]{40}$', arg):
            ca = arg
        elif arg.startswith('@'):
            handle = arg[1:]
        elif re.match(r'^[A-Za-z0-9_]{2,20}$', arg):
            handle = arg
        else:
            name = arg
    if not (handle or ca or name):
        return None
    if handle and con.execute('SELECT 1 FROM blocked_users WHERE author=?', (handle.lower(),)).fetchone():
        return None
    h_key = (handle or '').lower()
    ca_key = (ca or '').lower()
    name_key = (name or '').strip().lower()
    row = con.execute(
        "SELECT id FROM watchlist WHERE "
        "(handle IS NOT NULL AND lower(handle)=?) OR "
        "(ca IS NOT NULL AND lower(ca)=?) OR "
        "(?<>'' AND project_name IS NOT NULL AND lower(project_name)=?) LIMIT 1",
        (h_key, ca_key, name_key, name_key)).fetchone()
    if row:
        if tweet_id:
            last = str(tweet_id)
            con.execute(
                'UPDATE watchlist SET last_tweet_id=? WHERE id=? '
                'AND (last_tweet_id IS NULL OR CAST(last_tweet_id AS INTEGER) < CAST(? AS INTEGER))',
                (last, row['id'], last))
        con.execute("UPDATE watchlist SET status='active' WHERE id=? AND status='paused'", (row['id'],))
        con.commit()
        return row['id']
    # 有来源推文就记下来源 ID；没有则留空，watch 会按 added_at 过滤，不回溯历史
    last_id = str(tweet_id) if tweet_id else None
    cur = con.execute(
        'INSERT INTO watchlist(handle,project_name,website,ca,chain,added_at,added_from_tweet,last_tweet_id,status) '
        'VALUES(?,?,?,?,?,?,?,?,?)',
        (handle, name, website, ca, None, now_iso(), str(tweet_id) if tweet_id else None, last_id, 'active'))
    con.commit()
    return cur.lastrowid


def translate_tweet(text):
    """把单条英文推文翻成简洁中文；失败返回空串，由调用方回退。"""
    if not text:
        return ''
    code, resp = deepseek_json([
        {'role': 'system', 'content': '把这条英文推文翻译成简洁中文（1-2 句），保留项目名、$币名、数字，'
                                      '不添加评论。只输出 JSON：{"summary":"..."}'},
        {'role': 'user', 'content': text[:500]},
    ], max_tokens=300, timeout=25)
    if code == '200' and resp:
        try:
            s = json.loads(resp['choices'][0]['message']['content']).get('summary')
            if s:
                return str(s)[:400]
        except Exception:
            pass
    return ''


def watch_summary_text(name, evs):
    """把一次关注检查里的多条推文/官网变化交给 AI 总结；单条或失败时退回模板。"""
    tweets = [e for e in evs if e['kind'] == 'x_tweet']
    sites = [e for e in evs if e['kind'] == 'site_change']
    if not tweets and not sites:
        return '无更新'
    if len(tweets) == 1 and not sites:
        zh = translate_tweet((tweets[0]['summary'] or '')[:500])
        return zh or ('（翻译失败）' + (tweets[0]['summary'] or '')[:160])
    if not tweets and sites:
        return '官网内容有更新'
    payload = [{'text': (e['summary'] or '')[:350], 'url': e['url']} for e in tweets[:10]]
    code, resp = deepseek_json([
        {'role': 'system', 'content': '你在跟踪加密项目「%s」。根据最近推文用中文总结 2-3 条进展/公告；'
                                      '不要编造，不要给价格建议。只输出 JSON：{"summary":"..."}' % name},
        {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)},
    ], max_tokens=500, timeout=25)
    if code == '200' and resp:
        try:
            s = json.loads(resp['choices'][0]['message']['content']).get('summary')
            if s:
                return str(s)[:600]
        except Exception:
            pass
    parts = []
    for e in tweets[:3]:
        parts.append('• ' + (e['summary'] or '').replace('\n', ' ')[:100])
    if sites:
        parts.append('• 官网有更新')
    return '\n'.join(parts) or '有更新'


def event_links(evs, limit=5):
    def rank(e):
        s = (e['summary'] or '').lower()
        hot = any(k in s for k in ('mainnet', 'live on', 'launch', 'doors open', 'tge', 'now trading'))
        try:
            eid = int(e['id'] or 0)
        except Exception:
            eid = 0
        return (1 if hot else 0, eid)

    links = []
    for e in sorted(evs, key=rank, reverse=True):
        u = e['url']
        if u and u not in links:
            links.append(u)
    return links[:limit]


def watch_message(name, evs, prefix='关注更新'):
    """生成一条加重的关注更新消息：粗体横幅 + 分隔线 + AI/原文 + 相关推文。"""
    text = watch_summary_text(name, evs)
    tweets = [e for e in evs if e['kind'] == 'x_tweet']
    sites = [e for e in evs if e['kind'] == 'site_change']
    handle = (evs[0]['handle'] or '') if evs else ''
    lines = ['🔔🔔 <b>%s</b> 🔔🔔' % _esc(prefix or '关注更新')]
    focus = focus_hits(
        ' '.join([str(name or ''), str(handle or '')]),
        ' '.join(((e['summary'] or '') + ' ' + (e['url'] or '')) for e in evs))
    if focus:
        lines.insert(0, focus_banner(focus))
    if handle:
        lines.append('<b>%s</b> · %s' % (x_handle_link(handle), _esc(name)))
    else:
        lines.append('<b>%s</b>' % _esc(name))
    lines.append('━━━━━━━━━━━━━━━━')
    if len(tweets) == 1 and not sites:
        original = (tweets[0]['summary'] or '').replace('\n', ' ')[:300]
        lines.extend(['<b>📝 原文</b>', _esc(original), '<b>🤖 中文</b>', _esc(text)])
    else:
        lines.extend(['<b>🤖 总结</b>', _esc(text)])
    links = event_links(evs)
    if links:
        lines.append('<b>🔗 相关链接</b>' if sites else '<b>🔗 相关推文</b>')
        lines.extend(_esc(u) for u in links)
        if len([e for e in evs if e['url']]) > len(links):
            lines.append('…还有更多，仅列前 %d 条' % len(links))
    tw = sum(1 for e in evs if e['kind'] == 'x_tweet')
    st = sum(1 for e in evs if e['kind'] == 'site_change')
    meta = []
    if tw:
        meta.append('%d 条新推' % tw)
    if st:
        meta.append('官网有更新')
    if meta:
        lines.append('<i>（%s）</i>' % _esc(' / '.join(meta)))
    return '\n'.join(lines)


def watch_once(push_events=True):
    """扫描关注列表的 X 新推/官网变化；push_events=False 时只入库，供 /watchupd 汇总。"""
    con = connect()
    if paused(con):
        con.close()
        return 0
    if not budget_ok(con):
        log('budget exceeded, skip watch')
        con.close()
        return 0
    rows = con.execute(
        "SELECT * FROM watchlist WHERE status='active' "
        "AND lower(handle) NOT IN (SELECT author FROM blocked_users)").fetchall()
    interval = int(CFG['watchlist']['interval_sec'])
    now = datetime.now(UTC)
    due = []
    for w in rows:
        try:
            if w['last_checked'] and (now - datetime.fromisoformat(w['last_checked'])).total_seconds() < interval:
                continue
        except Exception:
            pass
        due.append(dict(w))
        con.execute('UPDATE watchlist SET last_checked=? WHERE id=?', (now_iso(), w['id']))
    con.commit()
    pushed = 0
    # X：按账号逐个查，避免 OR 查询结果被截断导致漏推
    for w in [x for x in due if x['handle']]:
        old_last = w['last_tweet_id']
        max_id = old_last
        try:
            added = datetime.fromisoformat(w['added_at']) if w.get('added_at') else None
        except Exception:
            added = None
        if old_last:
            since = ' since_id:' + str(old_last)
        else:
            since = ''
        q = 'from:' + w['handle'] + since
        cursor = ''
        pages = 0
        complete = False
        try:
            while pages < 5:
                code, data = tw_search(q, cursor)
                if code != '200' or not data:
                    break
                for t in (data.get('tweets') or []):
                    a = ((t.get('author') or {}).get('userName') or '').lower()
                    if a != (w['handle'] or '').lower():
                        continue
                    if added:
                        tt = tweet_datetime(t)
                        try:
                            if tt and tt < added:
                                continue
                        except Exception:
                            pass
                    tid = str(t.get('id'))
                    if old_last and tid <= old_last:
                        continue
                    ex = con.execute('SELECT id FROM watch_events WHERE watch_id=? AND kind=? AND url=?',
                                     (w['id'], 'x_tweet', t.get('url'))).fetchone()
                    if ex:
                        if not max_id or int(tid) > int(max_id):
                            max_id = tid
                        continue
                    con.execute('INSERT INTO watch_events(watch_id,kind,detected_at,summary,url,pushed) VALUES(?,?,?,?,?,0)',
                                (w['id'], 'x_tweet', now_iso(), (t.get('text') or '')[:300], t.get('url')))
                    if not max_id or int(tid) > int(max_id):
                        max_id = tid
                con.commit()
                if _provider() == 'twexapi':
                    n_page = len(data.get('tweets') or [])
                    budget_add(con, x=max(15, 15 * n_page) / 100000.0, calls=1, tweets=n_page)
                elif _provider() == 'tweetapi':
                    n_page = len(data.get('tweets') or [])
                    budget_add(con, x=float(CFG.get('tweetapi_unit_usd') or 0.00017), calls=1, tweets=n_page)
                else:
                    n_page = len(data.get('tweets') or [])
                    budget_add(con, x=max(15, 15 * n_page) / 100000.0, calls=1, tweets=n_page)
                pages += 1
                if not data.get('has_next_page'):
                    complete = True
                    break
                cursor = data.get('next_cursor') or ''
                if not cursor:
                    break
                time.sleep(0.5)
        except Exception:
            log('watch x fail: ' + traceback.format_exc()[:300])
        if complete and max_id and max_id != old_last:
            con.execute('UPDATE watchlist SET last_tweet_id=? WHERE id=?', (max_id, w['id']))
            w['last_tweet_id'] = max_id
            con.commit()
        elif not complete:
            # 分页没走完就失败（或撞到5页上限）：不推进 last_tweet_id，
            # 并恢复 last_checked，让下一轮重新扫描，避免永久漏掉更旧的页。
            con.execute('UPDATE watchlist SET last_checked=? WHERE id=?', (w.get('last_checked'), w['id']))
            con.commit()
            log('watch incomplete @%s pages=%d' % (w['handle'], pages))
    # 官网变更监测已移除（2026-12-26）：只关注 X 推文，不抓取官网、不发 site_change 通知。
    if not push_events:
        con.close()
        beat('watch', rows=len(rows), pushed=0)
        return 0
    # push events：按项目分组，一个项目一条 AI 总结，避免一晚上多条刷屏
    events = con.execute(
        "SELECT e.*, w.project_name, w.handle FROM watch_events e JOIN watchlist w ON w.id=e.watch_id "
        "WHERE e.pushed=0 AND w.status='active' "
        "AND (w.handle IS NULL OR lower(w.handle) NOT IN (SELECT author FROM blocked_users)) "
        "ORDER BY e.watch_id, e.id ASC").fetchall()
    groups = {}
    for e in events:
        groups.setdefault(e['watch_id'], []).append(e)
    for wid, evs in list(groups.items())[:10]:
        name = evs[0]['project_name'] or (('@' + evs[0]['handle']) if evs[0]['handle'] else '关注项目')
        handle = (evs[0]['handle'] or '') if evs else ''
        buttons = []
        if handle:
            buttons.append([{'text': '👤 打开 @%s' % handle, 'url': 'https://x.com/%s' % handle}])
        site = next((e['url'] for e in evs if e['kind'] == 'site_change' and e['url']), '')
        if site:
            buttons.append([{'text': '🌐 打开官网', 'url': site}])
        markup = {'inline_keyboard': buttons} if buttons else None
        resp = notify(watch_message(name, evs), parse_mode='HTML', reply_markup=markup)
        if resp.get('ok'):
            for e in evs:
                con.execute('UPDATE watch_events SET pushed=1 WHERE id=?', (e['id'],))
            con.commit()
            pushed += 1
            time.sleep(1.5)
    con.close()
    beat('watch', rows=len(rows), pushed=pushed)
    return pushed


def watch_update_summary(con):
    """立刻刷新关注列表并汇总成一条进度消息（/watchupd），不逐条推送。"""
    rows = con.execute(
        "SELECT * FROM watchlist WHERE status='active' "
        "AND lower(handle) NOT IN (SELECT author FROM blocked_users)").fetchall()
    if not rows:
        notify('👀 关注列表为空，用 /watch @handle 添加')
        return 'empty'
    con.execute("UPDATE watchlist SET last_checked=NULL WHERE status='active'")
    con.commit()
    watch_once(push_events=False)
    events = con.execute(
        "SELECT e.*, w.project_name, w.handle, w.ca FROM watch_events e JOIN watchlist w ON w.id=e.watch_id "
        "WHERE e.pushed=0 ORDER BY e.id ASC").fetchall()
    by = {}
    for e in events:
        by.setdefault(e['watch_id'], []).append(e)
    lines = ['🔔🔔 <b>关注更新汇总</b> 🔔🔔',
             '<i>%s</i>' % datetime.now(BJ).strftime('%m-%d %H:%M'),
             '━━━━━━━━━━━━━━━━']
    updated = 0
    for w in rows:
        evs = by.get(w['id']) or []
        name = w['project_name'] or (('@' + w['handle']) if w['handle'] else (w['ca'] or '项目'))
        name_label = _esc(name)
        if (w['notes'] or '').strip():
            name_label += ' · 📝 ' + _esc(w['notes'].strip()[:80])
        if not evs:
            lines.append('<b>▫️ %s</b>：无更新' % name_label)
            continue
        updated += 1
        focus = focus_hits(
            ' '.join([str(name or ''), str(w['handle'] or '')]),
            ' '.join((e['summary'] or '') for e in evs))
        summary = watch_summary_text(name, evs).replace('\n', '；')[:250]
        lines.append('<b>▫️ %s%s</b>：%s' % (
            '🔴 ' if focus else '', name_label, _esc(summary)))
        for u in event_links(evs, 3):
            lines.append('   ' + _esc(u))
    lines.append('<i>共 %d 个项目，%d 个有更新</i>' % (len(rows), updated))
    text = '\n'.join(lines)
    all_ok = True
    for chunk in split_text(text, 3500):
        resp = notify(chunk, parse_mode='HTML')
        if not resp.get('ok'):
            all_ok = False
            break
    if all_ok:
        for e in events:
            con.execute('UPDATE watch_events SET pushed=1 WHERE id=?', (e['id'],))
        con.commit()
    else:
        log('watchupd send fail; events remain pending')
    return text


def watch_tweet_summary(con, hours=24):
    """已关注项目最近 N 小时的推特更新总结（只读，不刷新、不改变推送状态）。"""
    try:
        hours = max(1, min(168, int(hours or 24)))
    except Exception:
        hours = 24
    since = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    rows = con.execute(
        "SELECT e.*, w.project_name, w.handle, w.website, w.notes FROM watch_events e "
        "JOIN watchlist w ON w.id=e.watch_id "
        "WHERE w.status='active' AND e.kind='x_tweet' AND e.detected_at>=? "
        "AND lower(w.handle) NOT IN (SELECT author FROM blocked_users) "
        "ORDER BY e.detected_at DESC, e.id DESC LIMIT 500", (since,)).fetchall()
    lines = [
        '📰 <b>已关注项目推特更新总结</b>',
        '<i>过去 %d 小时 · %s</i>' % (hours, datetime.now(BJ).strftime('%m-%d %H:%M')),
        '━━━━━━━━━━━━━━',
    ]
    if not rows:
        lines.append('这个时间窗内没有新推文')
    else:
        groups = {}
        for e in rows:
            groups.setdefault(e['watch_id'], []).append(e)
        lines.append('关注项目 %d 个 / 推特更新 %d 条' % (len(groups), len(rows)))
        watch_groups = []
        for wid, evs in list(groups.items())[:20]:
            e0 = evs[0]
            handle = e0['handle'] or ''
            name = e0['project_name'] or (('@' + handle) if handle else '关注项目')
            watch_groups.append((wid, evs, e0, handle, name, e0['notes'] or ''))
        summaries = {}
        with ThreadPoolExecutor(max_workers=4) as ex:
            futures = {ex.submit(watch_summary_text, item[4], item[1]): item[0] for item in watch_groups}
            for fut in as_completed(futures):
                wid = futures[fut]
                try:
                    summaries[wid] = fut.result()
                except Exception:
                    summaries[wid] = ''
        for wid, evs, e0, handle, name, notes in watch_groups:
            summary = summaries.get(wid) or '（总结失败）'
            lines.append('')
            head = '🔔 <b>%s</b>' % _esc(name)
            if handle and name.lstrip('@').lower() != handle.lower():
                head += ' · <b>%s</b>' % x_handle_link(handle)
            if notes.strip():
                head += ' · 📝 ' + _esc(notes.strip()[:80])
            lines.append(head)
            focus = focus_hits(
                ' '.join([str(name or ''), str(handle or '')]),
                ' '.join((e['summary'] or '') for e in evs))
            if focus:
                lines.append(focus_marker(focus))
            lines.append('🤖 <b>AI总结：%s</b>' % _esc(summary[:700]))
            links = event_links(evs, 5)
            if links:
                lines.append('<b>🔗 相关推文</b>')
                lines.extend(_esc(u) for u in links)
            lines.append('<i>%d 条新推</i>' % len(evs))
        if len(groups) > 20:
            lines.append('…还有 %d 个关注项目未列出' % (len(groups) - 20))
    lines.append('📋 已关注账号开放状态：/watchopen')
    text = '\n'.join(lines)
    for chunk in split_text(text, 3500):
        notify(chunk, parse_mode='HTML')
    return text


def watch_open_summary(con, hours=72, no_send=False, today_only=False):
    """已关注账号的开放状态总览（已开 / 待开有日期 / 未公布时间 / 人物 / 无法判断）。"""
    try:
        hours = max(1, min(168, int(hours or 72)))
    except Exception:
        hours = 72
    now = datetime.now(UTC)
    since = (now - timedelta(hours=hours)).isoformat()
    rows = con.execute(
        "SELECT e.*, w.project_name, w.handle, w.notes FROM watch_events e "
        "JOIN watchlist w ON w.id=e.watch_id "
        "WHERE w.status='active' AND e.kind='x_tweet' AND e.detected_at>=? "
        "AND lower(w.handle) NOT IN (SELECT author FROM blocked_users) "
        "ORDER BY e.detected_at DESC, e.id DESC LIMIT 800", (since,)).fetchall()
    groups = {}
    for e in rows:
        groups.setdefault(e['watch_id'], []).append(e)
    wrows = con.execute(
        "SELECT * FROM watchlist WHERE status='active' "
        "ORDER BY id").fetchall()
    wrows = [w for w in wrows if (w['handle'] or '').lower() not in {
        (r[0] or '').lower() for r in con.execute('SELECT author FROM blocked_users').fetchall()
    }]
    if not wrows:
        text = '⏰ <b>已关注 · 开放状态</b>\n关注列表为空。'
        if not no_send:
            notify(text, parse_mode='HTML')
        return text

    open_sys = (
        '你是已关注账号的开放状态整理器。根据给定账号的最近推文、项目名和备注，给这个账号选且只选一个 status：'
        'person=人物/KOL/艺术家/创始人个人号，不是项目官方号（例如 v神、创始人、艺术家）；'
        'upcoming=这是项目，还没开，而且推文原文明确写出未来开放/发售/上线时间；'
        'tba=这是项目，还没开，但只说了 soon/coming soon/即将开放，没给明确时间；'
        'live=项目所关注的机会已经对公众开放：公开发射台/mint 已开、正在 mint、mint 已结束、公售或 TGE 已完成；'
        '普通主网上线、产品更新、钱包/工具发版、投票进行中不算 live。'
        '若只是主网/产品在运行，但发射台/公售/mint 尚未开且没说时间，用 tba 并在 detail 说明；'
        '投票截止时间不是开放时间，不要当 upcoming。仅 early access、白名单或候补名单已开，不等于公开发售已开；'
        '如果 public/full open 有明确未来时间，仍判 upcoming，并在 detail 说明 early access 状态。'
        'unknown=信息不足，无法判断。'
        '现在 UTC=%s，北京时间=%s。tweet_at_utc 是由 snowflake id 算出的发帖时间。'
        '相对时间（tomorrow、今晚、in 2 hours、3:30pm UTC）按 tweet_at_utc 和原文时区换算。'
        '例：tweet_at_utc=2026-12-23T15:41:39Z，原文说“tomorrow 3pm UTC”，正确结果是 2026-12-24T15:00:00Z；'
        '不要把 tomorrow 按 now 的日期加一天。'
        '只输出 JSON：{"result":{"status":"", "detail":"简短中文状态/依据", "event":"mint 开放/公售/TGE 等",'
        '"open_time_utc":"YYYY-MM-DDTHH:MM:SSZ", "time_text":"原文时间原话", "source_url":"必须逐字使用输入的 url"}}。'
        'upcoming 必须给出含时区的未来 UTC 时间，不能凭 soon/coming soon 猜日期；'
        '时区不明确或无法确定日期时改为 tba。person/tba/live 不需要 open_time_utc；'
        'live 请说明已开/进行中/已结束，尽量给 source_url。不要因为粉丝少或无蓝V把项目当人物。'
    )

    def _parse_utc(s):
        try:
            d = datetime.fromisoformat(str(s or '').strip().replace('Z', '+00:00'))
            if d.tzinfo is None:
                return None
            return d.astimezone(UTC)
        except Exception:
            return None

    def classify_one(w):
        evs = []
        seen = set()
        for e in groups.get(w['id'], []):
            u = e['url'] or ''
            if not u or u in seen:
                continue
            seen.add(u)
            evs.append(e)
            if len(evs) >= 20:
                break
        payload = []
        by_url = {}
        by_url_time = {}
        for e in evs:
            m = re.search(r'/status/(\d+)', e['url'] or '')
            t_at = e['detected_at'] or now.isoformat()
            if m:
                try:
                    t_at = datetime.fromtimestamp(
                        ((int(m.group(1)) >> 22) + 1288834974657) / 1000, tz=UTC).isoformat()
                except Exception:
                    pass
            payload.append({'tweet_at_utc': t_at, 'url': e['url'] or '',
                            'text': (e['summary'] or '')[:300]})
            by_url[e['url'] or ''] = e
            by_url_time[e['url'] or ''] = t_at
        msg = json.dumps({
            'project': w['project_name'] or w['handle'] or '',
            'handle': w['handle'] or '',
            'notes': (w['notes'] or '')[:120],
            'now_utc': now.isoformat(),
            'tweets': payload,
        }, ensure_ascii=False)
        base = {
            'watch_id': w['id'], 'name': w['project_name'] or w['handle'] or '',
            'handle': w['handle'] or '', 'notes': w['notes'] or '',
            'status': 'unknown', 'detail': '没有足够信息判断',
            'event': '', 'time_text': '', 'open_time': None,
            'source_url': '', 'summary': '',
        }
        code, resp = deepseek_json([
            {'role': 'system', 'content': open_sys % (now.isoformat(), now.astimezone(BJ).isoformat())},
            {'role': 'user', 'content': msg},
        ], max_tokens=700, timeout=25)
        if code != '200' or not resp:
            return base
        try:
            raw = json.loads(resp['choices'][0]['message']['content'])
            result = raw.get('result') if isinstance(raw, dict) else None
            if not isinstance(result, dict):
                return base
        except Exception:
            return base
        status = str(result.get('status') or 'unknown').strip().lower()
        if status not in ('person', 'upcoming', 'tba', 'live', 'unknown'):
            status = 'unknown'
        base['status'] = status
        base['detail'] = str(result.get('detail') or '')[:200]
        base['event'] = str(result.get('event') or '')[:80]
        base['time_text'] = str(result.get('time_text') or '')[:100]
        url = str(result.get('source_url') or '').strip()
        e = by_url.get(url)
        if e:
            base['source_url'] = url
            base['summary'] = (e['summary'] or '')[:300]
        dt = _parse_utc(result.get('open_time_utc'))
        base['open_time'] = dt
        if status == 'upcoming' and dt and base['source_url'] and by_url_time.get(base['source_url']):
            try:
                tweet_dt = datetime.fromisoformat(
                    by_url_time[base['source_url']].replace('Z', '+00:00')).astimezone(UTC)
                low_text = (base['summary'] or '').lower()
                if 'tomorrow' in low_text or '明天' in low_text:
                    wanted = tweet_dt.date() + timedelta(days=1)
                    dt = dt.replace(year=wanted.year, month=wanted.month, day=wanted.day)
                    base['open_time'] = dt
                elif any(k in low_text for k in ('today', 'tonight', '今天', '今晚')):
                    wanted = tweet_dt.date()
                    dt = dt.replace(year=wanted.year, month=wanted.month, day=wanted.day)
                    base['open_time'] = dt
            except Exception:
                pass
        if status == 'upcoming':
            if not dt or dt <= now + timedelta(seconds=30):
                # The announced time is not a valid future time; keep the account, don't lose it.
                base['status'] = 'live' if dt and dt <= now else 'tba'
                if not base['detail']:
                    base['detail'] = '没有可确认的未来时间'
            elif not base['source_url']:
                base['status'] = 'tba'
                base['detail'] = (base['detail'] or '时间来源不明').replace('明确', '')
        return base

    results = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = [ex.submit(classify_one, w) for w in wrows]
        for fut in futures:
            try:
                results.append(fut.result())
            except Exception:
                log('watchopen classify fail: ' + traceback.format_exc()[:200])
    # If an AI call failed, keep the account visible as unknown.
    seen_wids = {r['watch_id'] for r in results}
    for w in wrows:
        if w['id'] not in seen_wids:
            results.append({'watch_id': w['id'], 'name': w['project_name'] or w['handle'] or '',
                            'handle': w['handle'] or '', 'notes': w['notes'] or '',
                            'status': 'unknown', 'detail': 'AI 判读失败', 'event': '',
                            'time_text': '', 'open_time': None, 'source_url': '', 'summary': ''})

    def heading(it, idx=None):
        name = it['name'] or it['handle'] or '关注账号'
        h = ('%d. <b>%s</b>' % (idx, _esc(name))) if idx else ('• <b>%s</b>' % _esc(name))
        if it['handle']:
            h += ' · ' + x_handle_link(it['handle'])
        if it['notes'].strip():
            h += ' · 📝 ' + _esc(it['notes'].strip()[:80])
        return h

    upcoming = sorted([r for r in results if r['status'] == 'upcoming'],
                      key=lambda x: x['open_time'] or now)
    tba = [r for r in results if r['status'] == 'tba']
    live = [r for r in results if r['status'] == 'live']
    people = [r for r in results if r['status'] == 'person']
    unknown = [r for r in results if r['status'] == 'unknown']
    if today_only:
        today_bj = now.astimezone(BJ).date()
        upcoming = [r for r in upcoming if r['open_time'] and r['open_time'].astimezone(BJ).date() == today_bj]
        tba, live, people, unknown = [], [], [], []
        head_title = '📅 <b>今日待开放 · 已关注</b>'
        subtitle = '<i>%s（北京时间）· 只列今天且有明确时间的公开开放</i>' % now.astimezone(BJ).strftime('%m-%d')
        sections = [('🕒 <b>今天开放</b>', upcoming)]
        empty_reason = '今天没有已关注项目的明确开放时间。' if not upcoming else ''
    else:
        head_title = '⏰ <b>已关注 · 开放状态</b>'
        subtitle = '<i>最近 %d 小时关注推文 · 以原推为准 · 共 %d 个账号</i>' % (hours, len(results))
        sections = [('🕒 <b>待开放 · 有明确时间</b>', upcoming),
                    ('⚪ <b>没开 · 未公布时间</b>', tba),
                    ('✅ <b>已开 / 已结束</b>', live),
                    ('👤 <b>人物（不是项目）</b>', people),
                    ('❔ <b>无法判断</b>', unknown)]
        empty_reason = ''

    # 先发一张紧凑的总览表，再按状态分组发明细（每组新气泡）。
    table_items = upcoming + tba + live + people + unknown
    table_limit = 40
    shown_table = table_items[:table_limit]

    def _vw(value):
        return sum(2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1 for ch in str(value))

    def _cell(value, width):
        value = str(value or '').replace('\n', ' ').strip()
        if _vw(value) > width:
            clipped = ''
            for ch in value:
                if _vw(clipped + ch) > width - 1:
                    break
                clipped += ch
            value = clipped + '…'
        return value + ' ' * max(0, width - _vw(value))

    status_word = {'upcoming': '待开放', 'tba': '没开', 'live': '已开',
                   'person': '人物', 'unknown': '未知'}
    lines = [head_title, subtitle]
    if shown_table:
        table_lines = [_cell('状态', 8) + _cell('项目', 20) + _cell('时间', 11)]
        for it in shown_table:
            nm = it['name'] or it['handle'] or ('#' + str(it['watch_id']))
            if it['status'] == 'upcoming' and it.get('open_time'):
                when = it['open_time'].astimezone(BJ).strftime('%m-%d %H:%M')
            elif it['status'] == 'tba':
                when = '未公布'
            elif it['status'] == 'live':
                when = '已开'
            else:
                when = '—'
            table_lines.append(
                _cell(status_word.get(it['status'], '未知'), 8) +
                _cell(nm, 20) + _cell(when, 11))
        lines.extend(['', '📊 <b>状态总览 · 北京时间</b>',
                      '<pre>' + _esc('\n'.join(table_lines)) + '</pre>',
                      '<i>点下方按钮可取消关注</i>'])
        if len(table_items) > table_limit:
            lines.append('…还有 %d 个账号未列入表格，/menu 查看全部' % (len(table_items) - table_limit))
    elif empty_reason:
        lines.append(empty_reason)
    if today_only:
        lines.extend(['', '全部关注状态：/watchopen'])
    top_text = '\n'.join(lines)

    detail_blocks = []
    for title, arr in sections:
        if not arr:
            continue
        block = [title]
        if arr is upcoming:
            for i, it in enumerate(arr[:15], 1):
                block.append(heading(it, i))
                block.append('   🕒 <b>%s（北京时间）</b>' % fmt_time(it['open_time'].isoformat()))
                if it['event']:
                    block.append('   🎯 ' + _esc(it['event']))
                if it['time_text']:
                    block.append('   📝 原文时间：' + _esc(it['time_text']))
                block.append('   🔗 ' + _esc(it['source_url']))
                block.append('   💬 原文：' + _esc(str(it['summary']).replace('\n', ' ')[:240]))
        else:
            for it in arr:
                block.append(heading(it))
                if it['detail']:
                    block.append('   ' + _esc(it['detail']))
                if it['source_url']:
                    block.append('   🔗 ' + _esc(it['source_url']))
        detail_blocks.append('\n'.join(block))

    text = top_text + (('\n\n' + '\n\n'.join(detail_blocks)) if detail_blocks else '')
    if no_send:
        return text
    # 总览表 + 一键取消关注按钮；每个账号一个按钮。
    kb = []
    kb_row = []
    for it in shown_table:
        h = str(it.get('handle') or '').lstrip('@')
        label = ('❌ 取消关注 @' + h) if h else ('❌ 取消关注 ' + str(it.get('name') or ('#' + str(it['watch_id'])))[:20])
        kb_row.append({'text': label, 'callback_data': 'wu:%s' % it['watch_id']})
        if len(kb_row) == 2:
            kb.append(kb_row)
            kb_row = []
    if kb_row:
        kb.append(kb_row)
    notify(top_text, parse_mode='HTML',
           reply_markup=({'inline_keyboard': kb} if kb else None))
    for blk in detail_blocks:
        for chunk in split_text(blk, 3500):
            notify(chunk, parse_mode='HTML')
            time.sleep(0.4)
    log('watchopen accounts=%d upcoming=%d tba=%d live=%d people=%d unknown=%d bubbles=%d' % (
        len(results), len(upcoming), len(tba), len(live), len(people), len(unknown), 1 + len(detail_blocks)))
    return text


def digest_prelaunch_lines(con):
    """6h 总结里的“还没开”栏目：发射台 / 待 Mint / 挖矿，AI 从 72h 预热项目里筛选。"""
    since = (datetime.now(UTC) - timedelta(hours=72)).isoformat()
    rows = con.execute(
        'SELECT j.project_id,j.stars,j.tags,j.reason,j.created_at,t.text,t.url,t.matched_terms,'
        'p.name AS p_name,p.handle AS p_handle,p.ca AS p_ca,p.chain AS p_chain '
        'FROM judgments j JOIN tweets t ON t.id=j.tweet_id '
        'LEFT JOIN projects p ON p.id=j.project_id '
        'WHERE j.created_at>=? AND j.relevant=1 AND j.project_id IS NOT NULL '
        'AND lower(t.author) NOT IN (SELECT author FROM blocked_users) '
        'ORDER BY j.created_at DESC LIMIT 3000', (since,)).fetchall()
    if not rows:
        return []
    by = {}
    for r in rows:
        by.setdefault(r['project_id'], []).append(r)
    strong_words = (
        'tba', 'at any time', 'ready to mint', 'mint date', 'mint time', 'mint price',
        'countdown', 'not yet', 'pre-launch', 'whitelist', 'hours until',
        '即将', '未定', '准备', '预告', 'soon', 'upcoming',
    )
    live_words = (
        'minted out', 'sold out', 'now trading', 'trades on', 'minting now',
        'mint is live', 'mint live', 'is live on', 'launched on', 'now open',
        'doors open', '已上线', '已开卖', '售罄', '已开mint', 'mint已开',
    )
    cands = []
    for pid, evs in by.items():
        evs = evs[:5]
        tags = ' '.join(e['tags'] or '' for e in evs)
        lows = ' '.join((e['text'] or '').lower() for e in evs)
        cat = ('launchpad' in tags or 'premint' in tags or 'earlymint' in tags
               or any(e['matched_terms'] == 'Q11' for e in evs)
               or 'mining' in lows or 'miner' in lows or 'pow' in lows or '挖矿' in lows
               or 'launchpad' in (evs[0]['p_name'] or '').lower())
        if not cat:
            continue
        strong = sum(1 for w in strong_words if w in lows)
        live = any(w in lows for w in live_words)
        if strong == 0 and not live:
            continue
        cands.append((pid, evs, strong, live))
    cands.sort(key=lambda x: (
        not bool(x[1][0]['p_ca']), x[2], int(x[1][0]['stars'] or 0),
        x[1][0]['created_at'] or ''), reverse=True)
    cands = cands[:30]
    if not cands:
        return []
    items = []
    for pid, evs, strong, live in cands:
        e = evs[0]
        items.append({
            'id': pid,
            'name': e['p_name'] or '',
            'handle': e['p_handle'] or '',
            'tags': e['tags'],
            'reason': (e['reason'] or '')[:100],
            'recent': [(x['reason'] or '')[:90] for x in evs[:3]],
            'text': (e['text'] or '').replace('\n', ' ')[:200],
            'ca': e['p_ca'] or '',
            'chain': e['p_chain'] or '',
            'date': e['created_at'],
        })
    messages = [
        {'role': 'system', 'content': (
            '你在筛选还没开放的加密项目，只看三类：发射台(launchpad)、待 mint（NFT/代币尚未开 mint）、'
            '挖矿（PoW/mining 尚未开矿或尚未上线）。排除已经开卖/已可交易/已 mint 完成/已上线正式发行的项目。'
            '特别注意：推文说工厂/合约已部署、合约 is live、ready to mint、等 BNB Chain 开放发行，'
            '但代币本身还没 mint/发行，仍算未开放，必须列出发射台；不要因为看到 is live 就排除。'
            '优先保留发射台平台本身尚未开放的项目。每个项目给 category(launchpad/mint/mining)、'
            'status（中文一句话说明为什么还没开）、summary（简短中文）。'
            '只输出 JSON：{"items":[{"project_id":数字,"category":"launchpad|mint|mining",'
            '"status":"...","summary":"..."}]}，最多 15 个。'
        )},
        {'role': 'user', 'content': json.dumps(items, ensure_ascii=False)},
    ]
    code, resp = deepseek_json(messages, max_tokens=1500, account=False)
    if code != '200' or not resp:
        log('prelaunch classifier failed code=%s' % code)
        return []
    usage = resp.get('usage') or {}
    try:
        cost = float(usage.get('prompt_tokens') or 0) * 0.30 / 1e6 + \
            float(usage.get('completion_tokens') or 0) * 1.20 / 1e6
        if cost > 0:
            budget_add(con, ai=cost)
    except Exception:
        log('prelaunch budget error: ' + traceback.format_exc()[:200])
    try:
        data = json.loads(resp['choices'][0]['message']['content'])
    except Exception:
        log('prelaunch parse error: ' + traceback.format_exc()[:200])
        return []
    by_id = {pid: evs for pid, evs, _strong, _live in cands}
    chosen = []
    seen = set()
    for it in data.get('items') or []:
        try:
            pid = int(it.get('project_id'))
        except Exception:
            continue
        cat = it.get('category') or ''
        status = str(it.get('status') or '').strip()
        if pid not in by_id or pid in seen or cat not in ('launchpad', 'mint', 'mining') or not status:
            continue
        chosen.append((pid, cat, status))
        seen.add(pid)
        if len(chosen) >= 15:
            break
    if not chosen:
        return []
    cat_label = {'launchpad': '发射台', 'mint': '待 Mint', 'mining': '挖矿'}
    cat_icon = {'launchpad': '🛠', 'mint': '🌱', 'mining': '⛏️'}
    out = [
        '',
        '🚀 <b>还没开：发射台 / Mint / 挖矿</b>',
        '<i>过去 72 小时预热，AI 筛选（最多 15 个）</i>',
    ]
    for i, (pid, cat, status) in enumerate(chosen, 1):
        e = by_id[pid][0]
        name = e['p_name'] or e['p_handle'] or '未命名'
        head = '%d. %s <b>%s</b>' % (i, cat_icon.get(cat, '•'), _esc(name))
        if e['p_handle']:
            head += ' · ' + x_handle_link(e['p_handle'])
        head += '（%s）' % cat_label[cat]
        fl = follow_link(e['p_handle'], con)
        if fl:
            head += ' ' + fl
        out.append(head)
        focus = focus_hits(
            ' '.join([str(name or ''), str(e['p_handle'] or ''),
                      str(e['p_chain'] or ''), str(e['p_ca'] or '')]),
            e['text'] or '')
        if focus:
            out.append('   ' + focus_marker(focus))
        out.append('   ⏳ ' + _esc(status[:140]))
        if e['url']:
            out.append('   ' + _esc(e['url']))
    return out


# ---------- 6h 总结 ----------
def digest_once(force=False, no_send=False, hours=6, slot_times=None, key_prefix='digest'):
    """定时/手动总结；默认 6h（00/06/12/18），可传 hours=24 生成 24h 总结。"""
    con = connect()
    now = datetime.now(BJ)
    slot = now.strftime('%H:00')
    times = CFG['digest']['times'] if slot_times is None else slot_times
    key = '%s:%s:%s' % (key_prefix, now.strftime('%Y-%m-%d'), slot)
    if not force:
        if paused(con):
            con.close()
            return 0
        if not budget_ok(con):
            log('digest skipped: budget exceeded')
            con.close()
            return 0
        if slot not in times or now.minute > 5:
            con.close()
            return 0
        if get_setting(con, key, '') == '1':
            con.close()
            return 0
    since = (now - timedelta(hours=hours)).astimezone(UTC).isoformat()
    min_opp = int(CFG['push'].get('min_opportunity_stars', 3))
    tw = con.execute('SELECT COUNT(*) c FROM tweets WHERE first_seen>=?', (since,)).fetchone()['c']
    ju = con.execute('SELECT COUNT(*) c FROM judgments WHERE created_at>=?', (since,)).fetchone()['c']
    pu = con.execute('SELECT COUNT(*) c FROM pushes WHERE pushed_at>=?', (since,)).fetchone()['c']
    we = con.execute('SELECT COUNT(*) c FROM watch_events WHERE detected_at>=?', (since,)).fetchone()['c']
    top_rows = con.execute(
        'SELECT j.*, t.url, t.author, t.created_at, t.text, p.name AS p_name, p.handle AS p_handle '
        'FROM judgments j JOIN tweets t ON t.id=j.tweet_id '
        'LEFT JOIN projects p ON p.id=j.project_id '
        'WHERE j.created_at>=? AND j.relevant=1 '
        'AND (COALESCE(j.opportunity_stars,0)>=? OR COALESCE(j.priority_stars,0)>=7) '
        'AND lower(t.author) NOT IN (SELECT author FROM blocked_users) '
        'ORDER BY COALESCE(j.priority_stars,0) DESC, COALESCE(j.opportunity_stars,0) DESC, '
        'COALESCE(j.ai_stars,j.stars) DESC, j.created_at DESC LIMIT 2000',
        (since, min_opp)).fetchall()
    groups = {}
    for r in top_rows:
        has_project = bool(r['project_id'] or r['project_handle'] or r['ca'] or r['project_name'])
        if r['project_id']:
            k = 'pid:%s' % r['project_id']
        elif (r['project_handle'] or '').strip():
            k = 'h:' + str(r['project_handle']).lower()
        elif (r['ca'] or '').strip():
            k = 'ca:' + str(r['ca']).lower()
        elif (r['project_name'] or '').strip():
            k = 'n:' + str(r['project_name']).lower()
        else:
            k = 'a:' + str(r['author'] or r['tweet_id']).lower()
        g = groups.get(k)
        if g is None:
            g = {'r': r, 'n': 0, 'project': has_project, 'latest': r['created_at'] or ''}
            groups[k] = g
        g['n'] += 1
        if (r['created_at'] or '') > g['latest']:
            g['latest'] = r['created_at']
    proj_groups = [g for g in groups.values() if g['project']]
    no_project = sum(g['n'] for g in groups.values() if not g['project'])
    proj_groups.sort(key=lambda g: (int(g['r']['priority_stars'] or 0),
                                    int(g['r']['opportunity_stars'] or 0),
                                    int(g['r']['ai_stars'] or g['r']['stars'] or 0),
                                    g['n'], g['latest'] or ''), reverse=True)
    title = ('📊 <b>X 扫推 %d小时总结 %s</b>' % (hours, now.strftime('%m-%d %H:00'))
             if hours != 6 else '📊 <b>X 扫推总结 %s</b>' % now.strftime('%m-%d %H:00'))
    lines = [
        title,
        '窗口：最近 %d 小时' % hours,
        '扫描 %d 条｜判读 %d 条｜推送 %d 条' % (tw, ju, pu),
    ]
    if we:
        lines.append('👀 关注更新 %d 条' % we)
    lines.append('有价值项目 %d 个 / 推文 %d 条' % (len(proj_groups), len(top_rows)))
    if no_project:
        lines.append('（另有 %d 条未识别项目的推文）' % no_project)
    if proj_groups:
        lines.append('🔥 <b>最值得看：</b>')
        for i, g in enumerate(proj_groups[:20], 1):
            r = g['r']
            tag = '（候选）' if int(r['ai_stars'] or r['stars'] or 0) < 4 else ''
            if (r['ca'] or '') or r['category'] == 'token_launch':
                tag += ' [已发币]'
            try:
                tg = json.loads(r['tags']) if r['tags'] else []
            except Exception:
                tg = []
            if tg:
                tag += ' [' + '/'.join(TAG_LABEL.get(t, t) for t in tg[:3]) + ']'
            suffix = ' ×%d' % g['n'] if g['n'] > 1 else ''
            name = r['p_name'] or r['project_name'] or r['p_handle'] or r['project_handle'] or r['author'] or ''
            pbadge = priority_label(r['priority_stars'])
            head = '%d. %s%s' % (i, (pbadge + ' ') if pbadge else '',
                                  '⭐' * int(r['ai_stars'] or r['stars'] or 0))
            cat = CAT.get(r['category'], '')
            if cat:
                head += ' ' + _esc(cat)
            head += '｜<b>%s</b>' % _esc(name)
            if suffix:
                head += suffix
            if tag:
                head += ' ' + _esc(tag)
            fl = follow_link(r['p_handle'] or r['project_handle'], con)
            if fl:
                head += ' ' + fl
            lines.append(head)
            focus = focus_hits(
                ' '.join([str(r['p_name'] or r['project_name'] or name or ''),
                          str(r['p_handle'] or r['project_handle'] or ''),
                          str(r['chain'] or ''), str(r['ca'] or ''),
                          str(r['author'] or '')]),
                r['text'] or '')
            if focus:
                lines.append('   ' + focus_marker(focus))
            if r['reason']:
                lines.append('   🤖 <b>AI总结：%s</b>' % _esc((r['reason'] or '')[:100]))
            if r['opportunity_stars']:
                lines.append('   💰 <b>机会：</b>%d/5' % int(r['opportunity_stars']))
            if r['certainty_stars'] is not None:
                lines.append('   📚 <b>确定性：</b>%d/5' % int(r['certainty_stars']))
            if r['action']:
                lines.append('   🛠 <b>可做：</b>' + _esc(str(r['action'])[:120]))
            if r['action_deadline']:
                lines.append('   ⏰ <b>截止：</b>' + _esc(str(r['action_deadline'])[:24]))
            if r['url']:
                lines.append('   ' + _esc(r['url']))
        if len(proj_groups) > 20:
            rest = sum(g['n'] for g in proj_groups[20:])
            lines.append('…还有 %d 个项目未列出（共 %d 条）' % (len(proj_groups) - 20, rest))
    try:
        prelaunch = digest_prelaunch_lines(con)
    except Exception:
        prelaunch = []
        log('prelaunch section error: ' + traceback.format_exc()[:300])
    # 每个大栏目单独一个气泡：主榜 / 还没开 / 费用。栏目内部再按 3500 字拆分。
    budget_lines = ['💵 <b>今日费用</b>']
    b = budget_row(con)
    budget_lines.append('💰 今日花费：X $%.2f（USD） / AI $%.2f（USD）' % (b['x_cost_usd'], b['ai_cost_usd']))
    if CFG['budget'].get('enabled', True) and CFG['budget'].get('monthly_enabled', True):
        month = datetime.now(UTC).strftime('%Y-%m')
        mx, ma, mt = budget_month_totals(con, month)
        budget_lines.append('📅 本月：X $%.2f + AI $%.2f = $%.2f / $%.2f（USD）' % (
            mx, ma, mt, float(CFG['budget']['monthly_usd'])))
    # 附上一条总结的跳转链接；发送成功后才把本条记为新的“上次总结”
    link, _last_at = summary_link(con)
    prev_mid = get_setting(con, 'last_summary_message_id') if link else ''
    if link:
        lines.insert(2, '↩️ 上次总结：点顶部引用跳转')
    bubbles = ['\n'.join(lines)]
    if prelaunch:
        prelaunch_text = '\n'.join(prelaunch).strip('\n')
        if prelaunch_text:
            bubbles.append(prelaunch_text)
    bubbles.append('\n'.join(budget_lines))
    text = '\n\n'.join(bubbles)
    if no_send:
        print(text)
        con.close()
        return 1
    first_resp = None
    all_ok = True
    chunks = []
    for bubble in bubbles:
        chunks.extend(split_text(bubble, 3500))
    for i, chunk in enumerate(chunks):
        reply_to = int(prev_mid) if (i == 0 and str(prev_mid or '').isdigit()) else None
        resp = notify(chunk, parse_mode='HTML', reply_to_message_id=reply_to)
        if not resp.get('ok') and reply_to:
            resp = notify(chunk, parse_mode='HTML')
        if not resp.get('ok'):
            all_ok = False
            log('digest chunk fail index=%d/%d' % (i + 1, len(chunks)))
        if first_resp is None:
            first_resp = resp
        if i < len(chunks) - 1:
            time.sleep(0.4)
    ok = bool(all_ok and first_resp and first_resp.get('ok'))
    if ok:
        set_setting(con, key, '1')
        remember_summary(con, first_resp, 'scheduled')
    con.close()
    beat('digest', sent=1 if ok else 0)
    return 1 if ok else 0


def digest24_once(force=False, no_send=False):
    """24小时总结：默认每天北京时间 08:00 定时发送；force=True 可立刻生成。"""
    times = CFG.get('digest', {}).get('daily_times')
    if times is None:
        times = ['08:00']
    return digest_once(force=force, no_send=no_send, hours=24,
                       slot_times=times, key_prefix='digest24')


def remember_summary(con, resp, kind='manual'):
    """记录本次总结的消息 ID/时间，供 /since、/last 生成跳转链接。"""
    if not (resp and resp.get('ok')):
        return False
    r = resp.get('result') or {}
    set_setting(con, 'last_summary_at', now_iso())
    set_setting(con, 'last_summary_message_id', str(r.get('message_id', '')))
    set_setting(con, 'last_summary_chat', str((r.get('chat') or {}).get('id', TG_CHAT)))
    set_setting(con, 'last_summary_kind', kind)
    return True


def summary_link(con):
    """返回 (tg://openmessage 跳转链接, 上次总结时间)；没有记录时链接为 None。"""
    mid = get_setting(con, 'last_summary_message_id')
    chat = get_setting(con, 'last_summary_chat') or TG_CHAT
    ts = get_setting(con, 'last_summary_at')
    if not mid:
        return None, ts
    if str(chat).startswith('-'):
        link = 'tg://openmessage?chat_id=%s&message_id=%s' % (chat, mid)
    else:
        link = 'tg://openmessage?user_id=%s&message_id=%s' % (chat, mid)
    return link, ts


def since_summary(con, min_stars=0):
    """立刻总结自上次总结以来的项目（按项目去重），附上次总结跳转链接。"""
    link, last_at = summary_link(con)
    since = last_at or (datetime.now(UTC) - timedelta(hours=6)).isoformat()
    min_opp = int(CFG['push'].get('min_opportunity_stars', 3))
    rows = con.execute(
        'SELECT j.*, t.url, t.author, t.created_at, t.text, p.name AS p_name, p.handle AS p_handle '
        'FROM judgments j JOIN tweets t ON t.id=j.tweet_id '
        'LEFT JOIN projects p ON p.id=j.project_id '
        'WHERE j.created_at>=? AND j.relevant=1 '
        'AND (COALESCE(j.opportunity_stars,0)>=? OR COALESCE(j.priority_stars,0)>=7) '
        'AND lower(t.author) NOT IN (SELECT author FROM blocked_users) '
        'AND j.stars>=? '
        'ORDER BY COALESCE(j.priority_stars,0) DESC, COALESCE(j.opportunity_stars,0) DESC, '
        'COALESCE(j.ai_stars,j.stars) DESC, j.created_at DESC LIMIT 2000',
        (since, min_opp, min_stars)).fetchall()
    lines = []
    if last_at:
        lines.append('📋 自上次总结（%s）以来' % fmt_time(last_at))
    else:
        lines.append('📋 最近 6 小时')
    if not rows:
        lines.append('没有新项目')
    else:
        groups = {}
        for r in rows:
            has_project = bool(r['project_id'] or r['project_handle'] or r['ca'] or r['project_name'])
            if r['project_id']:
                key = 'pid:%s' % r['project_id']
            elif (r['project_handle'] or '').strip():
                key = 'h:' + str(r['project_handle']).lower()
            elif (r['ca'] or '').strip():
                key = 'ca:' + str(r['ca']).lower()
            elif (r['project_name'] or '').strip():
                key = 'n:' + str(r['project_name']).lower()
            else:
                key = 'a:' + str(r['author'] or r['tweet_id']).lower()
            g = groups.get(key)
            if g is None:
                g = {'r': r, 'n': 0, 'project': has_project, 'latest': r['created_at'] or ''}
                groups[key] = g
            g['n'] += 1
            if (r['created_at'] or '') > g['latest']:
                g['latest'] = r['created_at']
        proj_groups = [g for g in groups.values() if g['project']]
        no_project = sum(g['n'] for g in groups.values() if not g['project'])
        proj_groups.sort(key=lambda g: (int(g['r']['priority_stars'] or 0),
                                        int(g['r']['opportunity_stars'] or 0),
                                        int(g['r']['ai_stars'] or g['r']['stars'] or 0),
                                        g['n'], g['latest'] or ''), reverse=True)
        lines.append('新增项目 %d 个 / 有价值推文 %d 条' % (len(proj_groups), len(rows)))
        if no_project:
            lines.append('（另有 %d 条未识别项目的推文）' % no_project)
        for i, g in enumerate(proj_groups[:20], 1):
            r = g['r']
            tag = ''
            if (r['ca'] or '') or r['category'] == 'token_launch':
                tag += ' [已发币]'
            try:
                tg = json.loads(r['tags']) if r['tags'] else []
            except Exception:
                tg = []
            if tg:
                tag += ' [' + '/'.join(TAG_LABEL.get(t, t) for t in tg[:3]) + ']'
            suffix = ' ×%d' % g['n'] if g['n'] > 1 else ''
            name = r['p_name'] or r['project_name'] or r['p_handle'] or r['project_handle'] or r['author'] or ''
            pbadge = priority_label(r['priority_stars'])
            head = '%d. %s%s' % (i, (pbadge + ' ') if pbadge else '',
                                  '⭐' * int(r['ai_stars'] or r['stars'] or 0))
            cat = CAT.get(r['category'], '')
            if cat:
                head += ' ' + _esc(cat)
            head += '｜<b>%s</b>' % _esc(name)
            if suffix:
                head += suffix
            if tag:
                head += ' ' + _esc(tag)
            fl = follow_link(r['p_handle'] or r['project_handle'], con)
            if fl:
                head += ' ' + fl
            lines.append(head)
            focus = focus_hits(
                ' '.join([str(r['p_name'] or r['project_name'] or name or ''),
                          str(r['p_handle'] or r['project_handle'] or ''),
                          str(r['chain'] or ''), str(r['ca'] or ''),
                          str(r['author'] or '')]),
                r['text'] or '')
            if focus:
                lines.append('   ' + focus_marker(focus))
            if r['reason']:
                lines.append('   🤖 <b>AI总结：%s</b>' % _esc((r['reason'] or '')[:100]))
            if r['opportunity_stars']:
                lines.append('   💰 <b>机会：</b>%d/5' % int(r['opportunity_stars']))
            if r['certainty_stars'] is not None:
                lines.append('   📚 <b>确定性：</b>%d/5' % int(r['certainty_stars']))
            if r['action']:
                lines.append('   🛠 <b>可做：</b>' + _esc(str(r['action'])[:120]))
            if r['action_deadline']:
                lines.append('   ⏰ <b>截止：</b>' + _esc(str(r['action_deadline'])[:24]))
            if r['url']:
                lines.append('   ' + _esc(r['url']))
        if len(proj_groups) > 20:
            rest = sum(g['n'] for g in proj_groups[20:])
            lines.append('…还有 %d 个项目未列出（共 %d 条）' % (len(proj_groups) - 20, rest))
    if link:
        lines.insert(2, '↩️ 上次总结：点顶部引用跳转')
    text = '\n'.join(lines)
    first_resp = None
    all_ok = True
    chunks = split_text(text, 3500)
    prev_mid = get_setting(con, 'last_summary_message_id') if last_at else ''
    for i, chunk in enumerate(chunks):
        reply_to = int(prev_mid) if (i == 0 and str(prev_mid or '').isdigit()) else None
        resp = notify(chunk, parse_mode='HTML', reply_to_message_id=reply_to)
        if not resp.get('ok') and reply_to:
            resp = notify(chunk, parse_mode='HTML')
        if not resp.get('ok'):
            all_ok = False
            log('since chunk fail index=%d/%d' % (i + 1, len(chunks)))
        if first_resp is None:
            first_resp = resp
        if i < len(chunks) - 1:
            time.sleep(0.4)
    if rows and all_ok:
        remember_summary(con, first_resp, 'manual')
    return text


def delete_watch(con, wid):
    """删除一个关注项及其动态；返回删除的动态数，找不到返回 -1。"""
    row = con.execute('SELECT id FROM watchlist WHERE id=?', (wid,)).fetchone()
    if not row:
        return -1
    n = con.execute('SELECT COUNT(*) c FROM watch_events WHERE watch_id=?', (wid,)).fetchone()['c']
    con.execute('DELETE FROM watch_events WHERE watch_id=?', (wid,))
    con.execute('DELETE FROM watchlist WHERE id=?', (wid,))
    con.commit()
    return n


def find_watch(con, arg):
    """按 @handle / CA / id 查找一条关注记录。"""
    arg = (arg or '').strip().lstrip('@')
    if not arg:
        return None
    return con.execute(
        "SELECT * FROM watchlist WHERE lower(handle)=lower(?) OR lower(ca)=lower(?) "
        "OR CAST(id AS TEXT)=? LIMIT 1", (arg, arg, arg)).fetchone()


def change_watch_handle(con, wid, new_handle):
    """手动改关注项的推特号；从当前时刻重新开始，不补历史。返回 (新handle, 错误)。"""
    new = (new_handle or '').strip().lstrip('@')
    if not re.match(r'^[A-Za-z0-9_]{1,15}$', new):
        return None, 'handle 格式不对'
    other = con.execute(
        "SELECT id FROM watchlist WHERE lower(handle)=lower(?) AND id<>?", (new, wid)).fetchone()
    if other:
        return None, '这个 handle 已经在关注列表里'
    now = now_iso()
    con.execute(
        "UPDATE watchlist SET handle=?, last_tweet_id=NULL, last_checked=?, added_at=?, "
        "website=NULL, website_hash=NULL WHERE id=?", (new, now, now, wid))
    con.commit()
    return new, None


def block_author(con, handle, reason=''):
    """屏蔽一个 X 作者：停止关注并过滤后续推送/总结。"""
    a = (handle or '').strip().lstrip('@').lower()
    if not a:
        return None
    con.execute('INSERT OR REPLACE INTO blocked_users(author,handle,added_at,reason) VALUES(?,?,?,?)',
                (a, a, now_iso(), reason))
    con.execute("UPDATE watchlist SET status='paused' WHERE lower(handle)=?", (a,))
    con.commit()
    return a


def unblock_author(con, handle):
    a = (handle or '').strip().lstrip('@').lower()
    if not a:
        return 0
    cur = con.execute('DELETE FROM blocked_users WHERE author=?', (a,))
    con.commit()
    return cur.rowcount


def show_watch_menu(chat_id, con, msg_id=None):
    """发送/刷新关注列表管理菜单：一行一个项目，带暂停/恢复/取消关注按钮。"""
    rows = con.execute(
        "SELECT id,handle,ca,project_name,status,notes FROM watchlist "
        "WHERE status IN ('active','paused') ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id").fetchall()
    lines = ['👀 关注列表管理', '点「➕ 添加关注」后发送 @handle，或直接 /watch @handle']
    if not rows:
        lines.append('（空）')
    for i, r in enumerate(rows, 1):
        display = (r['project_name'] or '').strip().lstrip('@')
        if not display:
            display = r['handle'] or ((r['ca'][:8] + '…') if r['ca'] else '#%s' % r['id'])
        line = '%d. <b>%s</b>' % (i, _esc(display))
        if r['status'] == 'paused':
            line += '（已暂停）'
        line += '  ' + unfollow_link(r['id'])
        lines.append(line)
        if r['handle']:
            lines.append('   🔗 https://x.com/%s' % r['handle'])
        if r['notes']:
            lines.append('   📝 %s' % _esc((r['notes'] or '')[:120]))
    lines.append('共 %d 个' % len(rows))
    if len(rows) > 15:
        lines.append('只显示前 15 个，更多用 /list all')
    kb = [[
        {'text': '➕ 添加关注', 'callback_data': 'wa:add'},
        {'text': '🔄 刷新', 'callback_data': 'wr'},
    ]]
    for r in rows[:15]:
        label = ('@' + r['handle']) if r['handle'] else ('#' + str(r['id']))
        toggle = ('⏸ ' + label, 'wp:%s' % r['id']) if r['status'] == 'active' else (
            '▶️ ' + label, 'wp:%s' % r['id'])
        kb.append([
            {'text': toggle[0], 'callback_data': toggle[1]},
            {'text': '🗑 删除', 'callback_data': 'wd:%s' % r['id']},
        ])
        kb.append([
            {'text': '📝 备注', 'callback_data': 'wn:%s' % r['id']},
            {'text': '✏️ 改推特', 'callback_data': 'we:%s' % r['id']},
        ])
    markup = {'inline_keyboard': kb}
    text = '\n'.join(lines)[:3500]
    if msg_id:
        return tg_call('editMessageText', {
            'chat_id': chat_id, 'message_id': msg_id, 'text': text, 'parse_mode': 'HTML',
            'reply_markup': markup, 'disable_web_page_preview': True})
    return tg_call('sendMessage', {
        'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML',
        'reply_markup': markup, 'disable_web_page_preview': True})


def three_star_batch_once(force=False, no_send=False):
    """每小时把 3 星强候选合并成一条 Top 10，避免逐条打断。"""
    push = CFG['push']
    if not bool(push.get('three_star_batch_enabled', True)):
        return 0
    interval = int(push.get('three_star_batch_interval_sec', 3600))
    topn = int(push.get('three_star_batch_top', 10))
    con = connect()
    if not force and paused(con):
        con.close()
        return 0
    now_ts = time.time()
    last = float(get_setting(con, 'cand3:last_ts', '0') or 0)
    if not force and last and now_ts - last < interval:
        con.close()
        return 0
    since = datetime.fromtimestamp(last, UTC).isoformat() if last else (
        datetime.now(UTC) - timedelta(seconds=interval)).isoformat()
    rows = con.execute("""
            SELECT j.tweet_id,j.created_at,j.stars,j.ai_stars,j.category,j.reason,j.project_name,
                   j.project_handle,j.ca,j.chain,j.tags,j.opportunity_stars,j.action,j.action_deadline,
                   t.url,t.text
        FROM judgments j JOIN tweets t ON t.id=j.tweet_id
        WHERE j.created_at>=? AND j.relevant=1 AND j.stars=3 AND COALESCE(j.opportunity_stars,0)>=3
          AND (j.tags LIKE '%launchpad%' OR j.tags LIKE '%new_mechanism%' OR j.tags LIKE '%backed%')
          AND (j.tags IS NULL OR j.tags NOT LIKE '%preview%')
          AND j.reason NOT LIKE '%预告%' AND j.reason NOT LIKE '%AMA%'
          AND lower(t.author) NOT IN (SELECT author FROM blocked_users)
          AND j.tweet_id NOT IN (SELECT tweet_id FROM cand3_log)
          AND j.tweet_id NOT IN (SELECT tweet_id FROM pushes WHERE status='ok')
        ORDER BY j.created_at DESC LIMIT 200
    """, (since,)).fetchall()
    seen = {}
    counts = {}
    for r in rows:
        k = str(r['project_handle'] or r['ca'] or r['project_name'] or r['tweet_id']).lower()
        counts[k] = counts.get(k, 0) + 1
        if k not in seen:
            seen[k] = r
    def rank(r):
        try:
            tg = json.loads(r['tags']) if r['tags'] else []
        except Exception:
            tg = []
        score = sum(1 for x in ('launchpad', 'new_mechanism', 'backed') if x in tg)
        if 'official' in tg:
            score += 1
        if 'audit' in tg:
            score += 1
        if r['ca']:
            score += 1
        if r['category'] in ('new_project', 'token_launch'):
            score += 1
        return (int(r['opportunity_stars'] or 0), score, r['created_at'] or '')

    cand = sorted(seen.values(), key=rank, reverse=True)[:topn]
    if not cand:
        set_setting(con, 'cand3:last_ts', str(now_ts))
        con.close()
        return 0
    lines = [
        '🏆 <b>3 星候选 · Top %d</b>' % len(cand),
        '🕒 过去 1 小时 · %s' % datetime.now(BJ).strftime('%m-%d %H:%M'),
        '━━━━━━━━━━━━━━',
        '',
    ]
    for i, r in enumerate(cand, 1):
        try:
            tg = json.loads(r['tags']) if r['tags'] else []
        except Exception:
            tg = []
        k = str(r['project_handle'] or r['ca'] or r['project_name'] or r['tweet_id']).lower()
        suffix = ' ×%d' % counts[k] if counts.get(k, 1) > 1 else ''
        name = r['project_name'] or r['project_handle'] or (r['ca'][:10] if r['ca'] else '未命名')
        title = '%d. <b>%s</b>%s' % (i, _esc(name), suffix)
        cat_label = CAT.get(r['category'], '')
        if cat_label:
            title += ' · ' + _esc(cat_label)
        fl = follow_link(r['project_handle'], con)
        if fl:
            title += ' ' + fl
        lines.append(title)
        focus = focus_hits(
            ' '.join([str(name or ''), str(r['project_handle'] or ''),
                      str(r['chain'] or ''), str(r['ca'] or '')]),
            r['text'] or '')
        if focus:
            lines.append(focus_marker(focus))
        meta = []
        seen_labels = set()
        for t in tg[:3]:
            label = TAG_LABEL.get(t, t)
            if label not in seen_labels:
                meta.append(label)
                seen_labels.add(label)
        if r['reason']:
            lines.append('🤖 <b>AI总结：%s</b>' % _esc((r['reason'] or '')[:100]))
        if r['opportunity_stars']:
            lines.append('💰 <b>机会：</b>%d/5' % int(r['opportunity_stars']))
        if r['action']:
            lines.append('🛠 <b>可做：</b>' + _esc(str(r['action'])[:120]))
        if r['action_deadline']:
            lines.append('⏰ <b>截止：</b>' + _esc(str(r['action_deadline'])[:24]))
        if (r['ca'] or '') and r['category'] != 'token_launch' and '已发币' not in seen_labels:
            meta.append('已发币')
        if meta:
            lines.append('🏷 ' + _esc(' · '.join(meta)))
        if r['url']:
            lines.append('🔗 ' + _esc(r['url']))
        if i < len(cand):
            lines.append('')
    lines.append('')
    lines.append('<i>3 星 = 早期/信息不足；每小时合并，不单独推</i>')
    text = '\n'.join(lines)
    if no_send:
        print(text)
        con.close()
        return 0
    chunks = split_text(text, 3500)
    all_ok = True
    for chunk in chunks:
        resp = notify(chunk, parse_mode='HTML')
        if not resp.get('ok'):
            all_ok = False
            break
    if all_ok:
        batch_id = str(int(now_ts))
        for r in cand:
            con.execute('INSERT OR IGNORE INTO cand3_log(tweet_id,sent_at,batch_id) VALUES(?,?,?)',
                        (r['tweet_id'], now_iso(), batch_id))
        con.commit()
        set_setting(con, 'cand3:last_ts', str(now_ts))
        beat('cand3', sent=1)
        con.close()
        return 1
    con.close()
    return 0


def three_star_loop():
    while not STOP.is_set():
        try:
            three_star_batch_once()
        except Exception:
            log('cand3 loop error: ' + traceback.format_exc()[:400])
        time.sleep(30)


# ---------- Bot ----------
def register_tg_commands():
    """把本系统的命令写到 Telegram 的 / 菜单，覆盖旧项目留下的菜单。"""
    resp = tg_call('setMyCommands', {'commands': TG_COMMANDS})
    if not resp.get('ok'):
        log('setMyCommands fail: %s' % str(resp)[:200])
    return resp


def bot_reply(chat_id, text):
    tg_call('sendMessage', {'chat_id': str(chat_id), 'text': text[:3500], 'disable_web_page_preview': 'true'})


def start_countdown(chat_id, label, seconds=30):
    """Send a visible countdown message; return (message_id, stop_event, thread)."""
    resp = tg_call('sendMessage', {
        'chat_id': str(chat_id),
        'text': '⏳ %s\n倒计时 %d 秒' % (_esc(label), int(seconds)),
        'disable_web_page_preview': 'true',
    })
    mid = str((resp.get('result') or {}).get('message_id') or '')
    stop = threading.Event()

    def ticker():
        for left in range(int(seconds) - 1, -1, -1):
            if stop.wait(1):
                return
            if not mid:
                return
            shown = ('⏳ %s… 约 %d 秒' % (_esc(label), left)) if left else (
                '⏳ %s… 还在处理，请稍等' % _esc(label))
            tg_call('editMessageText', {'chat_id': str(chat_id), 'message_id': mid, 'text': shown})

    th = None
    if mid:
        th = threading.Thread(target=ticker, daemon=True)
        th.start()
    return mid, stop, th


def finish_countdown(chat_id, mid, stop, th, final_text):
    stop.set()
    if th:
        th.join(timeout=1.2)
    if mid:
        tg_call('editMessageText', {'chat_id': str(chat_id), 'message_id': mid,
                                    'text': final_text[:3500]})


def add_watch_with_progress(chat_id, con, arg, site=None, pm=None, show_menu=True, tweet_id=None):
    """Add a watch with a visible countdown so slow network/API calls don't look stuck."""
    label = str(arg or ('这条推文' if tweet_id else '项目'))[:80]
    resp = tg_call('sendMessage', {
        'chat_id': str(chat_id),
        'text': '⏳ 正在添加 %s…\n倒计时 15 秒' % _esc(label),
        'parse_mode': 'HTML',
        'disable_web_page_preview': 'true',
    })
    mid = str((resp.get('result') or {}).get('message_id') or '')
    stop = threading.Event()

    def ticker():
        for left in range(14, -1, -1):
            if stop.wait(1):
                return
            if not mid:
                return
            shown = ('⏳ 正在添加 %s… 约 %d 秒' % (_esc(label), left)) if left else (
                '⏳ 正在添加 %s… 还在处理，请稍等' % _esc(label))
            tg_call('editMessageText', {
                'chat_id': str(chat_id), 'message_id': mid, 'text': shown, 'parse_mode': 'HTML'})

    th = None
    if mid:
        th = threading.Thread(target=ticker, daemon=True)
        th.start()
    try:
        wid = add_watch(con, arg, site=site, tweet_id=tweet_id)
    finally:
        stop.set()
        if th:
            th.join(timeout=1.2)
    if mid:
        final = ('✅ 已关注 #%s：%s' % (wid, _esc(label))) if wid else ('❌ 添加失败：%s' % _esc(label))
        tg_call('editMessageText', {'chat_id': str(chat_id), 'message_id': mid,
                                    'text': final[:3500], 'parse_mode': 'HTML'})
    if wid and show_menu:
        if pm:
            show_watch_menu(chat_id, con, int(pm))
        else:
            show_watch_menu(chat_id, con)
    return wid


def handle_update(con, u):
    if 'message' in u:
        m = u['message']
        chat_id = m['chat']['id']
        text = (m.get('text') or '').strip()
        if str(chat_id) != str(TG_CHAT) or not allowed_user((m.get('from') or {}).get('id')):
            log('ignored Telegram message from unauthorized chat/user')
            return
        await_key = 'await_watch_%s' % chat_id
        note_key = 'await_note_%s' % chat_id
        handle_key = 'await_handle_%s' % chat_id
        if text and not text.startswith('/'):
            hv = get_setting(con, handle_key, '')
            if hv:
                set_setting(con, handle_key, '')
                try:
                    wid_s, ts_s = hv.split(':', 1)
                    wid = int(wid_s)
                    fresh = time.time() - float(ts_s) < 300
                except Exception:
                    wid = 0
                    fresh = False
                if fresh:
                    new, err = change_watch_handle(con, wid, text)
                    if new:
                        bot_reply(chat_id, '已改推特：@%s（从当前时刻开始关注）' % new)
                        show_watch_menu(chat_id, con)
                    else:
                        bot_reply(chat_id, '修改失败：%s' % err)
                    return
            nv = get_setting(con, note_key, '')
            if nv:
                set_setting(con, note_key, '')
                try:
                    wid_s, ts_s = nv.split(':', 1)
                    wid = int(wid_s)
                    fresh = time.time() - float(ts_s) < 300
                except Exception:
                    wid = 0
                    fresh = False
                if fresh:
                    note = '' if text == '-' else text
                    con.execute('UPDATE watchlist SET notes=? WHERE id=?', (note[:300] or None, wid))
                    con.commit()
                    show_watch_menu(chat_id, con)
                    return
            ts = get_setting(con, await_key, '')
            if ts:
                try:
                    fresh = time.time() - float(ts) < 300
                except Exception:
                    fresh = False
                set_setting(con, await_key, '')
                if fresh:
                    parts = text.split()
                    pm = get_setting(con, 'await_watch_msg_%s' % chat_id, '')
                    set_setting(con, 'await_watch_msg_%s' % chat_id, '')
                    add_watch_with_progress(chat_id, con, parts[0],
                                            site=parts[1] if len(parts) > 1 else None,
                                            pm=pm, show_menu=True)
                    return
            if text.startswith('/cancel'):
                set_setting(con, await_key, '')
                set_setting(con, note_key, '')
                set_setting(con, handle_key, '')
                set_setting(con, 'await_watch_msg_%s' % chat_id, '')
                bot_reply(chat_id, '已取消')
            else:
                bot_reply(chat_id, '没有正在等待的输入。添加关注请点 /menu 里的「➕ 添加关注」，或直接发 /watch @handle')
            return
        if text.startswith('/start'):
            payload = text[len('/start'):].strip()
            if payload.lower().startswith('unfollow_'):
                try:
                    wid = int(payload.split('_', 1)[1])
                except Exception:
                    wid = 0
                row = con.execute(
                    'SELECT id,handle,project_name FROM watchlist WHERE id=?', (wid,)).fetchone()
                if row:
                    label = ('@' + row['handle']) if row['handle'] else ('#' + str(row['id']))
                    delete_watch(con, wid)
                    bot_reply(chat_id, '已取消关注 %s' % label)
                else:
                    bot_reply(chat_id, '这个关注项已经取消过了')
                return
            if payload.lower().startswith('watch_'):
                handle = payload[6:].strip().lstrip('@')
                if re.match(r'^[A-Za-z0-9_]{1,15}$', handle):
                    add_watch_with_progress(chat_id, con, handle, show_menu=False)
                else:
                    bot_reply(chat_id, '关注失败：账号格式不对')
                return
            try:
                register_tg_commands()
            except Exception:
                pass
            bot_reply(chat_id, 'X 扫推机器人已连接。\nchat_id=%s\n\n/menu 关注列表管理（按钮添加/删除）\n/since 自上次总结以来的项目\n/watchupd 刷新关注列表\n/status 状态\n/help 全部命令' % chat_id)
        elif text.startswith('/cancel'):
            set_setting(con, await_key, '')
            set_setting(con, note_key, '')
            set_setting(con, handle_key, '')
            set_setting(con, 'await_watch_msg_%s' % chat_id, '')
            bot_reply(chat_id, '已取消')
        elif text.startswith('/menu'):
            show_watch_menu(chat_id, con)
        elif text.startswith('/watchupd'):
            # 立刻刷新关注列表，汇总成一条进度（不逐条刷屏）
            mid, stop, th = start_countdown(chat_id, '正在刷新关注列表并汇总', seconds=30)
            ok = False
            try:
                watch_update_summary(con)
                ok = True
            except Exception:
                log('watchupd fail: ' + traceback.format_exc()[:300])
            finally:
                finish_countdown(chat_id, mid, stop, th,
                                 '✅ 关注列表已刷新，见下方' if ok else '❌ 刷新失败，请稍后再试')
        elif text.startswith('/today'):
            mid, stop, th = start_countdown(chat_id, '正在整理今天已关注项目的开放时间', seconds=30)
            ok = False
            try:
                watch_open_summary(con, 72, today_only=True)
                ok = True
            except Exception:
                log('today fail: ' + traceback.format_exc()[:300])
            finally:
                finish_countdown(chat_id, mid, stop, th,
                                 '✅ 今日待开放，见下方' if ok else '❌ 整理失败，请稍后再试')
        elif text.startswith('/watchopen'):
            arg = text[len('/watchopen'):].strip()
            hours = int(arg) if arg.isdigit() else 72
            hours = max(1, min(168, hours))
            mid, stop, th = start_countdown(
                chat_id, '正在整理已关注账号的开放状态（%d小时）' % hours, seconds=30)
            ok = False
            try:
                watch_open_summary(con, hours)
                ok = True
            except Exception:
                log('watchopen fail: ' + traceback.format_exc()[:300])
            finally:
                finish_countdown(chat_id, mid, stop, th,
                                 '✅ 已整理，见下方' if ok else '❌ 整理失败，请稍后再试')
        elif text.startswith('/watchsum'):
            arg = text[len('/watchsum'):].strip()
            hours = int(arg) if arg.isdigit() else 24
            hours = max(1, min(168, hours))
            mid, stop, th = start_countdown(
                chat_id, '正在汇总关注列表最近 %d 小时推特' % hours, seconds=30)
            ok = False
            try:
                watch_tweet_summary(con, hours)
                ok = True
            except Exception:
                log('watchsum fail: ' + traceback.format_exc()[:300])
            finally:
                finish_countdown(chat_id, mid, stop, th,
                                 '✅ 已汇总，见下方' if ok else '❌ 汇总失败，请稍后再试')
        elif text.startswith('/watch'):
            arg = text[len('/watch'):].strip()
            if not arg:
                show_watch_menu(chat_id, con)
                return
            parts = arg.split()
            add_watch_with_progress(chat_id, con, parts[0],
                                    site=parts[1] if len(parts) > 1 else None,
                                    show_menu=False)
        elif text.startswith('/unwatch'):
            arg = text[len('/unwatch'):].strip().lstrip('@')
            con.execute("UPDATE watchlist SET status='paused' WHERE lower(handle)=lower(?) OR lower(ca)=lower(?) OR CAST(id AS TEXT)=?",
                        (arg, arg, arg))
            con.commit()
            bot_reply(chat_id, '已暂停：%s' % arg)
        elif text.startswith('/delwatch'):
            arg = text[len('/delwatch'):].strip().lstrip('@')
            if not arg:
                bot_reply(chat_id, '用法：/delwatch @handle 或 0xCA 或 id')
                return
            row = con.execute(
                "SELECT id,handle,ca FROM watchlist WHERE lower(handle)=lower(?) OR lower(ca)=lower(?) OR CAST(id AS TEXT)=? LIMIT 1",
                (arg, arg, arg)).fetchone()
            if not row:
                bot_reply(chat_id, '没找到：%s' % arg)
            else:
                n = delete_watch(con, row['id'])
                bot_reply(chat_id, '已删除 #%s %s（%d 条动态）' % (
                    row['id'], row['handle'] or row['ca'] or '', n))
        elif text.startswith('/list'):
            arg = text[len('/list'):].strip().lower()
            where = "status='active'"
            if arg == 'all':
                where = "1=1"
            elif arg == 'paused':
                where = "status='%s'" % arg
            rows = con.execute("SELECT id,handle,ca,project_name,status,notes FROM watchlist WHERE " + where + " ORDER BY id").fetchall()
            if not rows:
                bot_reply(chat_id, '关注列表为空（%s）' % (arg or 'active'))
            else:
                out = []
                for r in rows:
                    line = '%s. [%s] %s %s %s' % (
                        r['id'], r['status'], r['handle'] or '', r['ca'] or '', r['project_name'] or '')
                    if r['handle']:
                        line += ' https://x.com/' + r['handle']
                    if r['notes']:
                        line += '\n   📝 ' + (r['notes'] or '')[:120]
                    out.append(line)
                bot_reply(chat_id, '\n'.join(out)[:3500])
        elif text.startswith('/blocked'):
            rows = con.execute(
                'SELECT author,reason,added_at FROM blocked_users ORDER BY added_at DESC LIMIT 100').fetchall()
            if not rows:
                bot_reply(chat_id, '屏蔽列表为空')
            else:
                bot_reply(chat_id, '🚫 屏蔽列表：\n' + '\n'.join('@%s' % r['author'] for r in rows)[:3500])
        elif text.startswith('/block'):
            arg = text[len('/block'):].strip().lstrip('@')
            if not arg:
                bot_reply(chat_id, '用法：/block @handle')
            else:
                block_author(con, arg, 'manual')
                bot_reply(chat_id, '已屏蔽 @%s（关注/推送/总结都会过滤）' % arg)
        elif text.startswith('/unblock'):
            arg = text[len('/unblock'):].strip().lstrip('@')
            if not arg:
                bot_reply(chat_id, '用法：/unblock @handle')
            else:
                n = unblock_author(con, arg)
                bot_reply(chat_id, ('已解除屏蔽 @%s' % arg) if n else '没找到 @%s' % arg)
        elif text.startswith('/note'):
            arg = text[len('/note'):].strip()
            if not arg:
                bot_reply(chat_id, '用法：/note @handle 内容（不填内容查看，- 清空）')
                return
            parts = arg.split(None, 1)
            row = find_watch(con, parts[0])
            if not row:
                bot_reply(chat_id, '没找到：%s' % parts[0])
                return
            label = ('@' + row['handle']) if row['handle'] else ('#' + str(row['id']))
            if len(parts) == 1:
                bot_reply(chat_id, ('%s 的备注：%s' % (label, row['notes'])) if row['notes']
                          else '%s 还没有备注' % label)
                return
            note = parts[1].strip()
            if note == '-':
                note = ''
            con.execute('UPDATE watchlist SET notes=? WHERE id=?', (note[:300] or None, row['id']))
            con.commit()
            bot_reply(chat_id, ('已清空 %s 的备注' % label) if not note
                      else ('已保存 %s 的备注：%s' % (label, note[:300])))
        elif text.startswith('/editwatch'):
            parts = text[len('/editwatch'):].strip().split()
            if len(parts) < 2:
                bot_reply(chat_id, '用法：/editwatch <旧handle|id> <新@handle>')
                return
            row = find_watch(con, parts[0])
            if not row:
                bot_reply(chat_id, '没找到：%s' % parts[0])
                return
            new, err = change_watch_handle(con, row['id'], parts[1])
            if new:
                bot_reply(chat_id, '已改推特：@%s（从当前时刻开始关注）' % new)
                show_watch_menu(chat_id, con)
            else:
                bot_reply(chat_id, '修改失败：%s' % err)
        elif text.startswith('/status'):
            b = budget_row(con)
            qs = con.execute('SELECT * FROM query_state ORDER BY query_id').fetchall()
            lines = ['状态 %s' % datetime.now(BJ).strftime('%m-%d %H:%M'),
                     '今日花费 X $%.2f（USD） / AI $%.2f（USD）' % (b['x_cost_usd'], b['ai_cost_usd'])]
            for q in qs:
                lines.append('%s last=%s' % (q['query_id'], q['last_run_at'] or '-'))
            bot_reply(chat_id, '\n'.join(lines))
        elif text.startswith('/budget'):
            b = budget_row(con)
            month = datetime.now(UTC).strftime('%Y-%m')
            mx, ma, mt = budget_month_totals(con, month)
            bg = CFG['budget']
            daily_on = bool(bg.get('enabled', True)) and bool(bg.get('daily_enabled', True))
            monthly_on = bool(bg.get('enabled', True)) and bool(bg.get('monthly_enabled', True))
            bot_reply(chat_id, '\n'.join([
                '今日 X $%.4f（USD） / AI $%.4f（USD） / 调用 %d / 推文 %d' % (
                    b['x_cost_usd'], b['ai_cost_usd'], b['calls'], b['tweets']),
                '本月：X $%.2f + AI $%.2f = $%.2f / $%.2f（USD）' % (
                    mx, ma, mt, float(bg['monthly_usd'])),
                '日上限：' + (('$%.2f' % float(bg['daily_usd'])) if daily_on else '已关闭'),
                '月上限：' + (('$%.2f' % float(bg['monthly_usd'])) if monthly_on else '已关闭'),
            ]))
        elif text.startswith('/pause'):
            set_setting(con, 'paused', '1')
            bot_reply(chat_id, '已暂停采集/判读/推送')
        elif text.startswith('/resume'):
            set_setting(con, 'paused', '0')
            bot_reply(chat_id, '已恢复')
        elif text.startswith('/digest'):
            arg = text[len('/digest'):].strip().lower()
            if arg in ('24', '24h'):
                digest24_once(force=True)
                bot_reply(chat_id, '已发送 24h 总结')
            else:
                digest_once(force=True)
                bot_reply(chat_id, '已发送 6h 测试总结')
        elif text.startswith('/since'):
            # 自上次总结以来的项目 + 上次总结跳转链接
            arg = text[len('/since'):].strip().lower()
            since_summary(con, 4 if arg in ('4', '4+', 'top') else 0)
        elif text.startswith('/last'):
            # 用引用条跳到上次总结；私聊 tg:// 深链在部分客户端无效
            mid = get_setting(con, 'last_summary_message_id')
            ts = get_setting(con, 'last_summary_at')
            if not mid:
                bot_reply(chat_id, '还没有总结记录')
            else:
                resp = tg_call('sendMessage', {
                    'chat_id': chat_id,
                    'text': '📋 上次总结：%s\n↩️ 点顶部引用跳转' % (fmt_time(ts) if ts else '?'),
                    'reply_to_message_id': int(mid),
                })
                if not resp.get('ok'):
                    bot_reply(chat_id, '上次总结：%s（原消息可能已找不到）' % (fmt_time(ts) if ts else '?'))
        elif text.startswith('/miss'):
            arg = text[len('/miss'):].strip()
            m = re.search(r'status/(\d+)', arg) or re.search(r'(\d{10,25})', arg)
            if not m:
                bot_reply(chat_id, '用法：/miss <推文链接或推文ID>')
            else:
                tid = m.group(1)
                t = tw_tweet(tid)
                if not t:
                    bot_reply(chat_id, '没查到这条推文：%s' % tid)
                else:
                    items = propose_keywords(t.get('text') or '', load_cfg_file().get('queries') or [])
                    if not items:
                        bot_reply(chat_id, 'AI 没给出候选词，可以把推文正文贴给我')
                    else:
                        lines = ['漏推分析：%s' % ("https://x.com/i/status/" + tid)]
                        for p, reason in items:
                            kid, _new = add_keyword_candidate(con, p, 'miss:' + tid, reason)
                            lines.append('#%s %s — %s' % (kid, p, reason))
                        lines.append('用 /kw ok <id> 启用，/kw no <id> 忽略')
                        bot_reply(chat_id, '\n'.join(lines))
        elif text.startswith('/kw'):
            body = text[len('/kw'):].strip()
            rest = body.split()
            sub = rest[0].lower() if rest else 'list'
            if sub in ('list', 'view', 'show', 'status'):
                bot_reply(chat_id, keyword_overview_text(con))
            elif sub in ('add', '+'):
                phrase = body[len(rest[0]):].strip() if rest else ''
                bot_reply(chat_id, add_dynamic_keyword(con, phrase))
            elif sub in ('candidates', 'cand'):
                rows = con.execute('SELECT id,query,enabled,source FROM keywords ORDER BY id DESC LIMIT 20').fetchall()
                if not rows:
                    bot_reply(chat_id, '还没有候选词；用 /miss <推文> 生成')
                else:
                    mark = {0: '待定', 1: '启用', 2: '拒绝'}
                    bot_reply(chat_id, '\n'.join('#%s [%s] %s' % (r['id'], mark.get(r['enabled'], r['enabled']), r['query']) for r in rows))
            elif sub in ('ok', 'enable'):
                kid = rest[1] if len(rest) > 1 else ''
                bot_reply(chat_id, activate_keyword(con, int(kid)) if kid.isdigit() else '用法：/kw ok <id>')
            elif sub in ('no', 'disable'):
                kid = rest[1] if len(rest) > 1 else ''
                if kid.isdigit():
                    con.execute('UPDATE keywords SET enabled=2 WHERE id=?', (int(kid),))
                    con.commit()
                    bot_reply(chat_id, '已拒绝 #%s' % kid)
                else:
                    bot_reply(chat_id, '用法：/kw no <id>')
            elif sub == 'report':
                keyword_report(con)
                bot_reply(chat_id, '已发送关键词报告')
            else:
                bot_reply(chat_id, '用法：/kw list|view | /kw add <词> | /kw candidates | /kw ok <id> | /kw no <id> | /kw report')
        elif text.startswith('/focus'):
            body = text[len('/focus'):].strip()
            parts = body.split(maxsplit=1)
            sub = parts[0].lower() if parts else 'list'
            arg = parts[1].strip() if len(parts) > 1 else ''
            if sub in ('add', '+'):
                bot_reply(chat_id, add_focus_keyword(arg))
            elif sub in ('del', 'delete', 'remove', '-'):
                bot_reply(chat_id, remove_focus_keyword(arg))
            elif sub in ('list', 'show', '') or not body:
                words = _focus_word_list(load_cfg_file())
                bot_reply(chat_id, '🔴 优先关键词：%s\n添加：/focus add <词>　删除：/focus del <词>' % (
                    ' / '.join(words) if words else '（无）'))
            else:
                bot_reply(chat_id, '用法：/focus add <词> | /focus del <词> | /focus list')
        elif text.startswith('/help'):
            try:
                register_tg_commands()
            except Exception:
                pass
            bot_reply(chat_id, HELP_TEXT)
        elif text.startswith('/'):
            bot_reply(chat_id, '这个命令不是当前 X 扫推的；发 /menu 或 /help 查看可用命令')
    elif 'callback_query' in u:
        cq = u['callback_query']
        data = cq.get('data') or ''
        chat_id = cq['message']['chat']['id']
        msg_id = cq['message']['message_id']
        if str(chat_id) != str(TG_CHAT) or not allowed_user((cq.get('from') or {}).get('id')):
            tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '未授权'})
            log('ignored Telegram callback from unauthorized chat/user')
            return
        if data.startswith('f:'):
            tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '已在关注列表'})
        elif data.startswith('w:'):
            tid = data[2:]
            tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '正在关注…'})
            wid = add_watch_with_progress(chat_id, con, '', tweet_id=tid, show_menu=False)
            if not wid:
                bot_reply(chat_id, '这条没识别到项目/合约，可以用 /watch @handle 手动加')
        elif data.startswith('i:'):
            tid = data[2:]
            row = con.execute('SELECT author FROM tweets WHERE id=?', (tid,)).fetchone()
            author = (row['author'] if row else '') or ''
            if not author:
                tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '找不到这条'})
            else:
                block_author(con, author, 'tg-block')
                set_setting(con, 'ignored:' + tid, '1')
                con.execute("UPDATE pushes SET status='blocked' WHERE tweet_id=?", (tid,))
                con.commit()
                tg_call('answerCallbackQuery', {
                    'callback_query_id': cq['id'], 'text': '已屏蔽 @%s' % author})
                resp = tg_call('deleteMessage', {'chat_id': chat_id, 'message_id': msg_id})
                if not resp.get('ok'):
                    tg_call('editMessageText', {
                        'chat_id': chat_id, 'message_id': msg_id,
                        'text': '已屏蔽 @%s（原卡片未删除）' % author})
        elif data == 'wa:add':
            set_setting(con, 'await_watch_%s' % chat_id, str(time.time()))
            set_setting(con, 'await_watch_msg_%s' % chat_id, '')
            set_setting(con, 'await_note_%s' % chat_id, '')
            set_setting(con, 'await_handle_%s' % chat_id, '')
            tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '请发送账号或 CA'})
            resp = tg_call('sendMessage', {
                'chat_id': chat_id,
                'text': '请发送 @handle 或 0xCA\n/cancel 取消',
                'reply_markup': {'inline_keyboard': [[{'text': '❌ 取消', 'callback_data': 'wa:cancel'}]]},
            })
            mid = (resp.get('result') or {}).get('message_id')
            if mid:
                set_setting(con, 'await_watch_msg_%s' % chat_id, str(mid))
        elif data == 'wa:cancel':
            set_setting(con, 'await_watch_%s' % chat_id, '')
            set_setting(con, 'await_watch_msg_%s' % chat_id, '')
            set_setting(con, 'await_note_%s' % chat_id, '')
            set_setting(con, 'await_handle_%s' % chat_id, '')
            tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '已取消'})
            tg_call('editMessageText', {'chat_id': chat_id, 'message_id': msg_id, 'text': '已取消'})
        elif data == 'wr':
            tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '已刷新'})
            show_watch_menu(chat_id, con, msg_id)
        elif data.startswith('wd:'):
            try:
                wid = int(data[3:])
            except Exception:
                wid = 0
            row = con.execute('SELECT id,handle FROM watchlist WHERE id=?', (wid,)).fetchone()
            n = delete_watch(con, wid)
            label = (('@' + row['handle']) if row and row['handle'] else ('#' + str(wid)))
            tg_call('answerCallbackQuery', {
                'callback_query_id': cq['id'],
                'text': ('已取消关注 ' + label) if n >= 0 else '没找到'})
            show_watch_menu(chat_id, con, msg_id)
        elif data.startswith('wp:'):
            try:
                wid = int(data[3:])
            except Exception:
                wid = 0
            row = con.execute('SELECT status FROM watchlist WHERE id=?', (wid,)).fetchone()
            if row:
                new = 'paused' if row['status'] == 'active' else 'active'
                con.execute('UPDATE watchlist SET status=? WHERE id=?', (new, wid))
                con.commit()
                tg_call('answerCallbackQuery', {
                    'callback_query_id': cq['id'], 'text': '已暂停' if new == 'paused' else '已恢复'})
            else:
                tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '没找到'})
            show_watch_menu(chat_id, con, msg_id)
        elif data.startswith('wu:'):
            try:
                wid = int(data[3:])
            except Exception:
                wid = 0
            row = con.execute(
                'SELECT id,handle,status,project_name FROM watchlist WHERE id=?', (wid,)).fetchone()
            if not row:
                tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '没找到'})
            else:
                label = ('@' + row['handle']) if row['handle'] else ('#' + str(row['id']))
                n = delete_watch(con, wid)
                msg = ('已取消关注 %s' % label) if n >= 0 else '没找到'
                tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': msg[:200]})
                bot_reply(chat_id, msg)
                # 只移掉刚点的那个按钮，其他账号还能继续取消关注。
                markup = (cq.get('message') or {}).get('reply_markup') or {}
                old_kb = markup.get('inline_keyboard') or []
                new_kb = []
                for kb_row in old_kb:
                    kept = [b for b in kb_row if not (isinstance(b, dict) and b.get('callback_data') == data)]
                    if kept:
                        new_kb.append(kept)
                if new_kb != old_kb:
                    tg_call('editMessageReplyMarkup', {
                        'chat_id': chat_id, 'message_id': msg_id,
                        'reply_markup': {'inline_keyboard': new_kb}})
        elif data.startswith('wn:'):
            try:
                wid = int(data[3:])
            except Exception:
                wid = 0
            row = con.execute('SELECT id,handle,ca,notes FROM watchlist WHERE id=?', (wid,)).fetchone()
            if not row:
                tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '没找到'})
            else:
                set_setting(con, 'await_note_%s' % chat_id, '%d:%s' % (wid, time.time()))
                set_setting(con, 'await_watch_%s' % chat_id, '')
                set_setting(con, 'await_watch_msg_%s' % chat_id, '')
                set_setting(con, 'await_handle_%s' % chat_id, '')
                label = ('@' + row['handle']) if row['handle'] else ('#' + str(row['id']))
                tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '请发送备注'})
                tg_call('sendMessage', {
                    'chat_id': chat_id,
                    'text': '请发送 %s 的备注\n当前：%s\n/cancel 取消，发送 - 清空' % (
                        label, (row['notes'] or '无')[:200]),
                    'reply_markup': {'inline_keyboard': [[{'text': '❌ 取消', 'callback_data': 'wa:cancel'}]]},
                })
        elif data.startswith('we:'):
            try:
                wid = int(data[3:])
            except Exception:
                wid = 0
            row = con.execute('SELECT id,handle,ca FROM watchlist WHERE id=?', (wid,)).fetchone()
            if not row:
                tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '没找到'})
            else:
                set_setting(con, 'await_handle_%s' % chat_id, '%d:%s' % (wid, time.time()))
                set_setting(con, 'await_watch_%s' % chat_id, '')
                set_setting(con, 'await_watch_msg_%s' % chat_id, '')
                set_setting(con, 'await_note_%s' % chat_id, '')
                label = ('@' + row['handle']) if row['handle'] else ('#' + str(row['id']))
                tg_call('answerCallbackQuery', {'callback_query_id': cq['id'], 'text': '请发送新推特'})
                tg_call('sendMessage', {
                    'chat_id': chat_id,
                    'text': '手动修改 %s 的项目推特\n当前：%s\n请发送新的 @handle（/cancel 取消）' % (
                        label, ('https://x.com/' + row['handle']) if row['handle'] else '无'),
                    'reply_markup': {'inline_keyboard': [[{'text': '❌ 取消', 'callback_data': 'wa:cancel'}]]},
                })


def bot_loop():
    con = connect()
    try:
        offset = int(get_setting(con, 'tg_offset', '0') or 0)
    except Exception:
        offset = 0
    con.close()
    try:
        register_tg_commands()
    except Exception:
        log('register commands error: ' + traceback.format_exc()[:300])
    log('bot loop start offset=%d' % offset)
    while not STOP.is_set():
        try:
            beat('bot', offset=offset)
            r = tg_call('getUpdates', {'offset': offset, 'timeout': 25,
                                       'allowed_updates': ['message', 'callback_query']}, timeout=40)
            if not r.get('ok'):
                time.sleep(3)
                continue
            for u in r.get('result', []):
                offset = int(u['update_id']) + 1
                con = connect()
                started = time.monotonic()
                try:
                    handle_update(con, u)
                finally:
                    con.close()
                elapsed = time.monotonic() - started
                if elapsed >= 2:
                    kind = 'callback' if u.get('callback_query') else 'message'
                    log('bot %s took %.1fs' % (kind, elapsed))
            con = connect()
            set_setting(con, 'tg_offset', str(offset))
            con.close()
            beat('bot', offset=offset)
        except Exception:
            log('bot error: ' + traceback.format_exc()[:400])
            time.sleep(3)


# ---------- 调度 ----------
def collector_loop():
    next_run = {}
    while not STOP.is_set():
        try:
            try:
                cfg = load_cfg_file()
            except Exception:
                cfg = CFG
            con = connect()
            is_paused = paused(con)
            ok = budget_ok(con)
            try:
                check_alerts(con)
            except Exception:
                log('alert check error: ' + traceback.format_exc()[:300])
            con.close()
            now = time.time()
            for q in cfg['queries']:
                if not q.get('enabled') or is_paused or not ok:
                    continue
                next_run.setdefault(q['id'], 0)
                if now >= next_run[q['id']]:
                    try:
                        collect_query(q)
                    except Exception:
                        log('collect error: ' + traceback.format_exc()[:400])
                    next_run[q['id']] = now + int(q['interval_sec'])
            beat('collector', paused=is_paused, budget_ok=ok)
        except Exception:
            log('collector loop error: ' + traceback.format_exc()[:400])
        time.sleep(2)


def judge_loop():
    while not STOP.is_set():
        try:
            judge_pending(30)
        except Exception:
            log('judge loop error: ' + traceback.format_exc()[:400])
        time.sleep(10)


def push_loop():
    while not STOP.is_set():
        try:
            push_pending(5)
        except Exception:
            log('push loop error: ' + traceback.format_exc()[:400])
        time.sleep(5)


def watch_loop():
    while not STOP.is_set():
        try:
            watch_once()
        except Exception:
            log('watch loop error: ' + traceback.format_exc()[:400])
        time.sleep(60)


def digest_loop():
    while not STOP.is_set():
        try:
            digest_once()
            digest24_once()
            now = datetime.now(BJ)
            if now.weekday() == 6 and now.hour == 10 and now.minute < 5:
                con = connect()
                key = 'kwreport:' + now.strftime('%Y-%m-%d')
                if get_setting(con, key, '') != '1':
                    keyword_report(con)
                    set_setting(con, key, '1')
                con.close()
        except Exception:
            log('digest loop error: ' + traceback.format_exc()[:400])
        time.sleep(60)


def run_forever():
    con = connect()
    ensure_schema(con)
    con.close()
    log('X scan starting: %d queries' % len(CFG['queries']))
    threads = [
        threading.Thread(target=collector_loop, daemon=True),
            threading.Thread(target=judge_loop, daemon=True),
            threading.Thread(target=push_loop, daemon=True),
            threading.Thread(target=three_star_loop, daemon=True),
            threading.Thread(target=watch_loop, daemon=True),
        threading.Thread(target=digest_loop, daemon=True),
        threading.Thread(target=bot_loop, daemon=True),
    ]
    for t in threads:
        t.start()
    while not STOP.is_set():
        beat('main', ts=time.time())
        time.sleep(5)


# ---------- 自检 / 单次 ----------
def selftest():
    print('config:', CFG_PATH)
    errs = validate_config()
    if errs:
        for err in errs:
            print('CONFIG ERROR:', err)
        return 1
    print('queries:', len(CFG['queries']), 'chat:', TG_CHAT)
    for q in CFG['queries']:
        print('  %s %s len=%d interval=%ss probe=%s' % (q['id'], q['name'], len(q['query']), q['interval_sec'], q.get('probe')))
        if len(q['query']) > 512:
            print('  !! query too long')
            return 1
    con = connect()
    ensure_schema(con)
    tabs = [r['name'] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    print('db tables:', ','.join(tabs))
    con.close()
    r = tg_call('getMe', timeout=20)
    print('telegram:', 'OK @' + (r.get('result') or {}).get('username', '?') if r.get('ok') else 'FAIL %s' % r.get('raw', r))
    tw_code, b = tw_balance()
    print('twitter balance:', tw_code, json.dumps(b, ensure_ascii=False) if b else '-')
    ds_code, d = deepseek_json([{'role': 'user', 'content': 'Reply with JSON {"ok":true}'}], max_tokens=50)
    print('deepseek:', ds_code, (d or {}).get('usage'))
    return 0 if r.get('ok') and tw_code == '200' and ds_code == '200' else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--run', action='store_true')
    ap.add_argument('--selftest', action='store_true')
    ap.add_argument('--check-config', action='store_true')
    ap.add_argument('--once', action='store_true')
    ap.add_argument('--collect-only', action='store_true')
    ap.add_argument('--judge-only', action='store_true')
    ap.add_argument('--push-only', action='store_true')
    ap.add_argument('--digest', action='store_true')
    ap.add_argument('--digest24', action='store_true')
    ap.add_argument('--mock', action='store_true')
    ap.add_argument('--no-send', action='store_true')
    args = ap.parse_args()

    if args.check_config:
        errs = validate_config()
        for err in errs:
            print('CONFIG ERROR:', err)
        print('config %s: %s' % (CFG_PATH, 'OK' if not errs else 'FAILED'))
        return 0 if not errs else 1
    if args.selftest:
        return selftest()
    if args.digest:
        return 0 if digest_once(force=True, no_send=True) else 1
    if args.digest24:
        return 0 if digest24_once(force=True, no_send=True) else 1
    if args.mock:
        con = connect()
        ensure_schema(con)
        now = now_iso()
        con.execute('INSERT OR REPLACE INTO tweets(id,created_at,author,author_id,followers,blue,text,url,lang,metrics_json,matched_terms,first_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    ('900000000000000001', now, 'mock_project', '1', 12000, 1,
                     'Mock Project just launched on BSC, fair launch, CA 0x1234567890abcdef1234567890abcdef12345678. https://x.com/mock/status/1',
                     'https://x.com/mock/status/1', 'en', '{}', 'Q1', now))
        con.execute('INSERT OR REPLACE INTO tweets(id,created_at,author,author_id,followers,blue,text,url,lang,metrics_json,matched_terms,first_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    ('900000000000000002', now, 'spam', '2', 100, 1,
                     'A WhatsApp group exclusively for $ABC holders is now live! #Stocks',
                     'https://x.com/spam/status/2', 'en', '{}', 'Q1', now))
        con.commit()
        n = judge_batch(con, con.execute("SELECT * FROM tweets WHERE id LIKE '90000000000000000%'").fetchall())
        con.close()
        print('mock judged', n)
        push_pending(10, no_send=True)
        return 0
    if args.once or args.collect_only or args.judge_only or args.push_only:
        con = connect()
        ensure_schema(con)
        con.close()
        if args.once or args.collect_only:
            for q in CFG['queries']:
                if q.get('enabled'):
                    print(collect_query(q))
        if args.once or args.judge_only:
            print('judged', judge_pending(30))
        if args.once or args.push_only:
            print('pushed', push_pending(5, no_send=args.no_send))
        return 0
    if args.run:
        errs = validate_config()
        if errs:
            for err in errs:
                print('CONFIG ERROR:', err)
            return 1
        run_forever()
        return 0
    ap.print_help()
    return 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        STOP.set()
        sys.exit(0)
