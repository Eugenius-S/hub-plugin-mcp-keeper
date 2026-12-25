#!/usr/bin/env python3
"""mcp-keeper — the process of the plugin: watches the OAuth logins of the MCP servers the hub gives to its sessions
and says so before work stops on a lost one.

What it watches: the servers of hub.json `mcp.<name>.server` plus the MCP servers (also plugins') that live hub sessions
carry now (session info) - not ~/.claude.json of a plain Claude Code. Of them the remote ones: an OAuth login, or
`headers`/`headersHelper` (the helper runs with a limit, the server gets an initialize with those headers; values stay in
memory). A stdio server is never started, and `claude mcp list` is never run.

Every `every_minutes` (15) one pass, per server:
  1. the stored access (Claude Code credentials, read only, never written but the Claude Design slot) goes in an `initialize` request to the
     server's own address: 401/403 - the login is rejected.
  2. the access has expired and there is a refresh token: Claude Code refreshes it itself, under its own lock - the
     plugin asks `claude mcp get <server>` (this server only, at most once an hour, never for a one-time login) with a
     time limit, the whole process tree is killed when it runs over, and the output is parsed in memory, never stored.
The token goes only to https (http - only to localhost) and never through a redirect. The plugin never exchanges an MCP
refresh token itself (Claude Design's is the one exception, below), and keeps away from a refresh Claude Code is doing
right now (its mcp-refresh-*.lock is fresh).
Claude Code knows ~/.claude.json and plugins, not the hub catalog: "no such server" is not a verdict - then the word of
the hub's live sessions counts (needs-auth - lost, after the second pass; connected - live).
Lost is only an explicit refusal (401/403, "needs authentication", an erased record, a token that cannot be refreshed).
A timeout, no network, 5xx - "later", nothing is said. A pass runs only after COOLDOWN seconds of a live network
without sleep (the wall clock jumping away from the monotonic one); a new loss is told only if a second pass
CONFIRM_AFTER seconds later sees it too.

To the owner: one urgent message per pass with the servers that are newly lost. One alarm per server per day, kept on
disk: it is repeated only after the server was seen live and was lost again, and never within a day of the last one; the
whole plugin says at most `max_alarms` a day. Sessions that work with a lost server get one line.
Never a server never logged in (state "first" when sessions wait for it: one line to the Hub Developer per name, again
after 14 days while it stays so) and never a duplicate unless `check_duplicates` is on. The Hub Developer is woken only by
what needs an answer or an action: a first login to ask the owner for; the first sign of a loss goes to the log.

Out: the fact ext.<name>.checked, owner.notify (urgent - a quiet Telegram summary would swallow it), a short message
to the sessions that are working with this server right now, and the status in the plugin's channel (for its view).
The state files hold server names, states and times only - no command lines, arguments, headers or addresses (of the
Claude Design refresh token only a short hash, to know a refused one).
Since 0.14.0 the core does the rest (Plugin API 1.31, core/mcpwatch): it reconnects a failed server in the sessions, lists
the servers that wait for a sign-in in its strip and signs in from there. The plugin sends no reconnect of its own and starts
no login; the view's "Reconnect" asks the core (mcp.reconnect_requested).

cover (off by default; true or a list of machine names): every MCP server of this machine - the hub catalog,
~/.claude.json, enabled plugins - each with its holder (by): claude, headers, conduit (read only: the hub's conduit
module refreshes it, a parallel refresh kills the pair), mcp-remote / auth-keeper (stdio with mcp-remote: its stored
login in ~/.mcp-auth is read, never exchanged), program (any other stdio: skipped, never started), local, none. A loss
then goes at once to the log (stdout; the Hub Developer is not woken), to the owner only after owner_after_passes (2) more passes, never one
auth-keeper holds (it tells the owner itself). Refreshing ahead is not done: `claude mcp get` does not refresh a live
access, Claude Code keeps the login itself under mcp-refresh-*.lock.
Claude Design (an http server on api.anthropic.com/v1/design/) has no mcpOAuth record: Claude Code signs in to it with the
design scope of its own login (claudeAiOauth) or a separate designOauth slot of the same credentials, refreshed under
.design_oauth_refresh.lock; the keeper reads that slot (0.14.2), and a lost one is fixed with /design-login.
Since 0.15.0 it keeps that slot alive itself (design_heal, on by default): Claude Code refreshes it only when a session
uses Claude Design and erases it on a refused exchange, and the refresh token rotates - a `claude mcp get` killed in the
middle lost it (03.12). So it is never asked through claude; while a hub session carries Claude Design, a pass takes
Claude Code's own lock and exchanges the refresh token as Claude Code does when the access has under 30 minutes left (or
the server refused it), writes the new pair first into its own keychain item (hub-mcp-keeper-design; elsewhere a
0600 file in its folder) and then into the slot, only while the slot still holds the old refresh token. A slot that is
gone or older than that copy is put back from it. At most 3 failed exchanges a day; a refused refresh token
(invalid_grant) is never tried again - then /design-login. A log line "mcp-keeper: design: ..." for each, no values.

Settings - hub.json extensions[<plugin>]: every_minutes (15), warn_days (3), ignore ([names]), one_time ([names]),
max_alarms (6 a day), ask_claude (true), design_heal (true), net_check_minutes (5), stale_days (2), check_duplicates (false), cover (false), owner_after_passes (2), read_only ([names]), quiet_until (epoch or "YYYY-MM-DDTHH:MM" in the hub
timezone); hub.json mcp_auth_ignore is honoured too.
"""
import datetime, glob, hashlib, json, os, re, shutil, signal, socket, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request

from tail import Tail, posted

KEY = os.environ.get("HUB_EXTENSION") or "mcp-keeper"   # hub.json extensions key: <account>:mcp-keeper from the market
NAME = KEY.split(":")[-1]                                # channel and fact name
STATE = os.environ.get("HUB_STATE_DIR") or os.path.expanduser("~/.hub-core")
HOME = os.path.join(STATE, "mcp-keeper")
NOTE_ID = "mcp"
DAY = 24 * 3600
ONE_TIME = ("canva",)     # servers whose refresh token works once: a lost exchange loses the login
EVERY = 15                # minutes between passes
REMIND_DAYS = 14         # a never-logged-in server or a duplicate is told to the Hub Developer once, again after so many days
FORGET_DAYS = 30          # ... and forgotten when it has not been seen for so long
MAX_ALARMS = 6            # messages to the owner a day, the whole plugin
START_DELAY = 60          # first pass after a start: the hub restarts in batches
AGAIN_AFTER = 600         # the process was restarted - a pass not more often than this
CONFIRM_AFTER = 300       # a new loss - checked again after this many seconds
RECHECK = 30              # "needs authentication" - asked again after this many seconds
ASK_EVERY = 3600          # `claude mcp get` about one server - not more often than this
GET_TIMEOUT = 90          # a `claude mcp get` run over this is killed, with everything it started
KILL_GRACE = 3            # seconds between SIGTERM and SIGKILL of that tree
COOLDOWN = 300            # a pass only after this many seconds of live network without sleep
WAKE_JUMP = 60            # wall clock ran away from the monotonic one by more - the machine slept
NET_STEP = 30             # the loop looks at the clock this often (cheap: no network)
NET_EVERY = 5             # minutes between TCP checks of the network in the idle loop (net_check_minutes)
STALE_DAYS = 2            # an access expired this long that Claude Code cannot be asked about - shown in the view
LOCK_FRESH = 300          # a refresh lock of Claude Code younger than this: someone is refreshing right now
MAX_WAIT = 1800
LOGIN_POLL = 5            # seconds between looks at the plugin channel for a click in the view
FRESH_EVERY = 30          # seconds between looks for a server that appeared since the last pass
LOGIN_FRESH = 600         # a click older than this is not run (the process was down)
LOGIN_SHOW = 3600         # how a reconnect from the view went stays in the row this long
SWITCH_SHOW = 300         # "terminal opened" stays in the row this long
TRIES = 3
RETRIES = 3               # a server the pass could not judge is asked again this many times before it shows as lost
RETRY_PAUSE = 20          # seconds between those tries
REJECT_PAUSE = 60         # a 401/403 is asked again after this many seconds (credentials read anew) before it is a loss
ENDING = 300              # an access with a refresh token refused this close to its end is taken as expired, not lost
RECONNECT_WAIT = 15       # a reconnect from the view: the sessions take it in, then this one server is checked again
RECHECK_ASYNC = True      # tests: the check after a click runs in the same thread
LOCK = threading.Lock()   # one pass at a time: the loop and the check after a click write the same state
NET_HOSTS = (("api.anthropic.com", 443), ("github.com", 443))
KEYCHAIN = "Claude Code-credentials"
DESIGN_PATH = "/v1/design/"   # Claude Design: Claude Code's own login with the design scope, not an mcpOAuth record
DESIGN_SCOPE = "user:design:read"
DESIGN_LOCK = ".design_oauth_refresh.lock"   # Claude Code's lock (proper-lockfile: a mkdir'd folder, stale after 60 s)
DESIGN_LOCK_STALE = 60
DESIGN_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"   # where Claude Code exchanges the design refresh token
DESIGN_CLIENT_ID = "59637612-477b-4836-a601-b0589eda7704"   # Claude Code's design client, when the slot names none
DESIGN_BACKUP = "hub-mcp-keeper-design"   # the keeper's own keychain item: its copy of the slot, written before the slot
DESIGN_AHEAD = 1800       # the design access is refreshed when it has less than this left (Claude Code waits to 5 min)
DESIGN_FAILS = 3          # failed design exchanges a day, then none until the day is over
UA = "hub-mcp-keeper (mcp-remote compatible)"   # Cloudflare answers 403 "1010" to Python-urllib
DENIED = "denied"         # probe_open: a 403 - not a request to log in
HELPER_TIMEOUT = 30       # a headersHelper run over this is killed: "later"
STATES = ("ok", "lost", "later", "first", "skip")
HOLDERS = ("claude", "headers", "conduit", "auth-keeper", "mcp-remote", "program", "none", "local")
ACCOUNTS = ("oauth", "key", "ms365", "workiq")   # 0.7.3: what "Another login" does for a row, see open_terminal
OWNER_AFTER = 2           # cover: the owner hears of a loss only when this many more passes still see it
READ_ONLY = ("conduit",)  # cover: logins another part of the hub refreshes - only looked at, never through claude
LIVE = ("idle", "busy", "dialog")   # sessions with a process: their MCP status is Claude Code's own fresh word

STR = {
    "en": {
        "why_stale": "the access expired {days} days ago and Claude Code does not know this server - the hub's sessions "
                     "refresh it when they use it",
        "title": "MCP logins",
        "lost_topic": "MCP login lost",
        "lost": "MCP login lost: {names} - log in:",
        "lost_line": "\u2022 {name} - {why}: {fix}",
        "why_wiped": "the stored login was erased (the server was live with it)",
        "dup": "MCP duplicate: {names} - the same server as a plugin's; Claude Code loads the user one and the plugin's "
               "login is never refreshed:",
        "dup_line": "\u2022 {name} hides {plugin}: claude mcp remove {name} -s user",
        "why_auth": "needs authentication",
        "why_rejected": "the server rejects the access (HTTP {code})",
        "why_expires": "the token without refresh expires {day}",
        "why_expired": "the token without refresh has expired",
        "to_session": "MCP {server}: the login is lost, the owner is told. Its tools fail until then - do not repeat "
                      "the calls in a loop; work without it or wait, the hub reconnects it after the login.",
        "status": "MCP: {ok} connected, {bad} lost",
        "status_first": "MCP: {ok} connected, {bad} lost, {first} never logged in",
        "why_no_word": "no word from the running sessions yet",
        "why_no_word_program": "a program, not started here: no word from the running sessions yet",
        "why_no_proxy": "mcp-remote cannot reach the server: this machine has a proxy, but the args have no --enable-proxy "
                        "(the connection times out and closes)",
        "fix_proxy": "add \"--enable-proxy\" after the address in the args of {name} (hub.json mcp.{name}.server.args), "
                     "then: hub mcp reconnect {name}",
        "why_closed": "the connection closes at start, the login and the proxy flag are in place",
        "proxy": "MCP does not connect, the cause is known: {lines}",
        "proxy_line": "\u2022 {name}: {why}. {fix}",
        "switch_unknown": "no other account can be connected to this server from here",
        "switch_noclaude": "Claude Code was not found",
        "switch_failed": "the terminal did not open",
        "switch_hint": "In Claude Code: /mcp, choose {name}, Clear authentication, then Authenticate. "
                       "In the browser choose the other account.",
        "switch_hint_program": "{name} logs in with its own program: it signs out first, then asks for a new login "
                               "(a code and a page to open). Sign in with the other account.",
        "switch_hint_key": "{name} works with a key, not a browser login. To use another account: make a new key in "
                           "the service's settings (where the old one came from) and tell the hub in the chat: "
                           "change the {name} key.",
        "switch_no_program": "the login program of this server was not found",
        "why_unclear": "no clear answer after {tries} tries",
        "why_first": "never logged in; sessions wait for it",
        "first": "MCP never logged in: {names} - sessions get these servers but nobody has logged in yet (not a lost "
                 "login). One login per server is enough, every session picks it up:",
        "first_line": "\u2022 {name}: hub mcp login {hub} {name}",
        "why_helper": "the headersHelper failed (exit {code})",
        "why_helper_out": "the headersHelper printed no headers",
        "why_headers": "the server rejects the headers (HTTP {code})",
        "fix_headers": "renew the key of hub.json mcp.{name}.server",
        "fix_mcp": "/mcp in Claude Code -> {name}",
        "fix_design": "/design-login in Claude Code",
        "first_line_fix": "\u2022 {name}: {fix}",
        "why_local": "a server on this machine: no login",
        "why_header_key": "key in --header: no login needed",
        "why_program": "a program with its own login: not started, not checked",
        "why_ms365": "a program with its own login: auth-keeper checks it (--verify-login)",
        "why_read_only": "the access lives 15 minutes; the hub's conduit module refreshes it when it is used - only looked at",
        "why_remote_expired": "the mcp-remote access has expired and auth-keeper did not refresh it ahead",
        "why_remote_later": "the mcp-remote access has expired: mcp-remote refreshes it at its start",
        "dev": "MCP: first sign of a lost login (the owner hears only if it stays lost for {passes} more passes):",
        "dev_line": "\u2022 {name} ({by}) - {why}: {fix}",
        "reconnect_unknown": "the hub does not give this server to sessions",
        "login_nohub": "the hub command was not found",
        "add_bad_name": "the name may hold letters, digits, - and _ (up to 40 characters)",
        "add_bad_url": "the address must be https (http only for this machine), with no login, key or query in it",
        "add_exists": "this name or address is already there",
        "add_noclaude": "Claude Code was not found",
        "add_claude_failed": "Claude Code did not add the server",
        "add_hub_failed": "the hub did not take the server",
        "add_hub_busy": "the hub was busy and did not take the server: try again",
        "remove_unknown": "this server cannot be removed from here",
        "remove_noclaude": "Claude Code was not found",
        "remove_failed": "Claude Code did not remove it",
        "remove_still": "Claude Code said it was removed, but the server is still there",
    },
    "ru": {
        "why_stale": "доступ истёк {days} дн. назад, а Claude Code этот сервер не знает: хаб освежит его, когда сессия "
                     "им воспользуется",
        "title": "Входы MCP",
        "lost_topic": "Слетел вход MCP",
        "lost": "Слетел вход MCP: {names}. Войди:",
        "lost_line": "\u2022 {name}, {why}: {fix}",
        "why_wiped": "запись входа стёрта (до этого сервер с ней работал)",
        "dup": "Дубль MCP: {names}. Это тот же сервер, что у плагина; Claude Code берёт пользовательский, вход плагина "
               "не освежается:",
        "dup_line": "\u2022 {name} скрывает {plugin}: claude mcp remove {name} -s user",
        "why_auth": "ждёт входа",
        "why_rejected": "сервер отвергает доступ (HTTP {code})",
        "why_expires": "токен без refresh истекает {day}",
        "why_expired": "токен без refresh истёк",
        "to_session": "MCP {server}: слетел вход, владелец знает. До входа его инструменты не работают — не повторяй "
                      "вызовы по кругу; работай без него или подожди, после входа хаб переподключит сервер.",
        "status": "MCP: подключены {ok}, слетели {bad}",
        "status_first": "MCP: подключены {ok}, слетели {bad}, не входили {first}",
        "why_no_word": "работающие сессии пока о нём не говорят",
        "why_no_word_program": "программа, здесь не запускается: работающие сессии пока о ней не говорят",
        "why_no_proxy": "mcp-remote не доходит до сервера: на машине есть прокси, а в args нет --enable-proxy "
                        "(соединение зависает и закрывается)",
        "fix_proxy": "добавь \"--enable-proxy\" после адреса в args {name} (hub.json mcp.{name}.server.args), "
                     "потом: hub mcp reconnect {name}",
        "why_closed": "соединение закрывается при запуске, вход и флаг прокси на месте",
        "proxy": "MCP не подключается, причина известна: {lines}",
        "proxy_line": "\u2022 {name}: {why}. {fix}",
        "switch_unknown": "к этому серверу отсюда другой аккаунт не подключить",
        "switch_noclaude": "Claude Code не найден",
        "switch_failed": "терминал не открылся",
        "switch_hint": "В Claude Code: /mcp, выбери {name}, Clear authentication, затем Authenticate. "
                       "В браузере выбери другой аккаунт.",
        "switch_hint_program": "{name} входит своей программой: она сначала выходит, потом просит новый вход "
                               "(код и страницу, которую надо открыть). Войди под другим аккаунтом.",
        "switch_hint_key": "{name} работает по ключу, а не по входу в браузере. Чтобы подключить другой аккаунт: "
                           "сделай новый ключ в настройках сервиса (там же, где брал прежний) и скажи хабу в чате: "
                           "смени ключ {name}.",
        "switch_no_program": "программа входа этого сервера не найдена",
        "why_unclear": "нет ясного ответа после {tries} попыток",
        "why_first": "ни разу не входили, сессии ждут входа",
        "first": "MCP без входа: {names}. Сессии получают эти серверы, но в них ещё ни разу не входили (это не слёт). "
                 "Хватит одного входа на сервер, все сессии подхватят:",
        "first_line": "\u2022 {name}: hub mcp login {hub} {name}",
        "why_helper": "headersHelper не сработал (код {code})",
        "why_helper_out": "headersHelper не выдал заголовков",
        "why_headers": "сервер отвергает заголовки (HTTP {code})",
        "fix_headers": "обнови ключ в hub.json mcp.{name}.server",
        "fix_mcp": "/mcp в Claude Code -> {name}",
        "fix_design": "/design-login в Claude Code",
        "first_line_fix": "\u2022 {name}: {fix}",
        "why_local": "сервер на этой машине: входа нет",
        "why_header_key": "ключ в --header: вход не нужен",
        "why_program": "программа со своим входом: не запускается, не проверяется",
        "why_ms365": "программа со своим входом: её проверяет auth-keeper (--verify-login)",
        "why_read_only": "доступ живёт 15 минут, его освежает модуль conduit хаба при использовании, мы только смотрим",
        "why_remote_expired": "доступ mcp-remote истёк, auth-keeper не освежил его заранее",
        "why_remote_later": "доступ mcp-remote истёк: mcp-remote освежит его при запуске",
        "dev": "MCP: первый признак слёта входа (владелец узнает, только если не оживёт ещё {passes} прохода):",
        "dev_line": "\u2022 {name} ({by}), {why}: {fix}",
        "reconnect_unknown": "хаб не выдаёт этот сервер сессиям",
        "login_nohub": "команда hub не найдена",
        "add_bad_name": "в названии буквы, цифры, - и _ (до 40 знаков)",
        "add_bad_url": "адрес должен быть https (http только для этой машины), без входа, ключа и параметров в нём",
        "add_exists": "такое название или адрес уже есть",
        "add_noclaude": "Claude Code не найден",
        "add_claude_failed": "Claude Code не добавил сервер",
        "add_hub_failed": "хаб не принял сервер",
        "add_hub_busy": "хаб был занят и не принял сервер: попробуй ещё раз",
        "remove_unknown": "этот сервер отсюда не удалить",
        "remove_noclaude": "Claude Code не найден",
        "remove_failed": "Claude Code не удалил",
        "remove_still": "Claude Code ответил, что удалил, но сервер на месте",
    },
}


# ───── language, settings, state ─────
def lang():
    """Hub language at the moment of use (it may change while the process lives)."""
    try:
        from core import i18n
        return i18n.current()
    except Exception:   # noqa: BLE001 - no core on the path (tests) or a broken settings file
        return (os.environ.get("HUB_LANG") or "en").split("-")[0].lower()


def tr(key, **params):
    base = (lang() or "en").split("-")[0].lower()
    text = (STR.get(base) or STR["en"]).get(key) or STR["en"][key]
    return text.format(**params) if params else text


def config_path():
    if os.environ.get("HUB_CONFIG"):
        return os.environ["HUB_CONFIG"]
    try:
        from core import catalog
        return catalog.config_path(STATE)
    except Exception:   # noqa: BLE001
        return os.path.join(STATE, "hub.json")


def config():
    try:
        with open(config_path(), "rb") as f:
            raw = f.read()
        return json.loads(raw.decode("utf-8-sig")) or {}
    except (OSError, ValueError):
        return {}


def parse_quiet(value, tz):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        when = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if when.tzinfo is None and tz:
        try:
            import zoneinfo
            when = when.replace(tzinfo=zoneinfo.ZoneInfo(str(tz)))
        except Exception:   # noqa: BLE001 - no tz database (Windows without tzdata): local time
            pass
    return when.timestamp()


def settings():
    cfg = config()
    own = (cfg.get("extensions") or {}).get(KEY) or {}
    skip = cfg.get("mcp_auth_ignore")
    return {"every": max(1.0, float(own.get("every_minutes") or EVERY)) * 60,
            "warn_days": float(own.get("warn_days", 3)),
            # the built-in one-time servers cannot be switched off: a setting only adds to them
            "one_time": {short(x) for x in list(ONE_TIME) + list(own.get("one_time") or [])},
            "net_every": max(1.0, float(own.get("net_check_minutes") or NET_EVERY)) * 60,
            "stale_days": max(0.0, float(own.get("stale_days", STALE_DAYS))),
            "quiet_until": parse_quiet(own.get("quiet_until"), cfg.get("timezone")),
            "max_alarms": max(1, int(own.get("max_alarms") or MAX_ALARMS)),
            "ask_claude": own.get("ask_claude", True) is not False,
            "design_heal": own.get("design_heal", True) is not False,
            "check_duplicates": own.get("check_duplicates", False) is True,
            "cover": cover_on(own.get("cover")),
            "owner_after": max(0, int(own.get("owner_after_passes", OWNER_AFTER))),
            "read_only": {short(x) for x in list(READ_ONLY) + list(own.get("read_only") or [])},
            "auth_keeper": any(short(k) == "auth-keeper" and isinstance(v, dict) and not v.get("disabled")
                               for k, v in (cfg.get("extensions") or {}).items()),
            "ignore": {str(x).lower() for x in list(own.get("ignore") or []) + list(skip if isinstance(skip, list) else [])}}


def cover_on(value):
    """cover: true, or a list of machine names (hub.json settings travel between machines: a list keeps it on one)."""
    if value is True:
        return True
    if not isinstance(value, list):
        return False
    host = socket.gethostname().lower()
    return any(str(x).lower() in (host, host.split(".")[0]) for x in value)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    for _ in range(5):   # Windows: os.replace over a file another process reads - PermissionError for a moment
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.2)
    os.replace(tmp, path)


def load_state():
    return read_json(os.path.join(HOME, "state.json")) or {}


def save_state(st):
    write_json(os.path.join(HOME, "state.json"), st)


def put(type, data, entity=None):
    from core import spool
    spool.put(os.path.join(STATE, "spool"), type, entity, data, src="ext:" + KEY)


def short(name):
    """plugin:canva:canva and canva are one service: ignore lists and 'one alarm a day' go by it."""
    return str(name).split(":")[-1].lower()


def ignored(name, ignore):
    return str(name).lower() in ignore or short(name) in ignore


# how a server is written for a person: the machine name stays the key (commands, status.json), the view shows this
NAMES = {"icons8mcp": "Icons8", "openai-developer-docs": "OpenAI Docs", "ms365": "MS365", "spytrend": "SpyTrend",
         "higgsfield-use-after-effects": "Higgsfield After Effects"}
WORDS = {"github": "GitHub", "ms365": "MS365", "icons8": "Icons8", "openai": "OpenAI", "mcp": "MCP", "ae": "AE"}


def human(name):
    """plugin:<plugin>:<server> -> the server; hyphens -> spaces; a capital letter; known spellings (GitHub, MS365...)."""
    base = str(name).split(":")[-1].strip()
    if base.lower() in NAMES:
        return NAMES[base.lower()]
    words = [w for w in re.split(r"[-_\s]+", base) if w]
    return " ".join(WORDS.get(w.lower(), w[:1].upper() + w[1:]) for w in words) or str(name)


# ───── commands ─────

def text_of(raw):
    try:
        from platforms import current
        return current.output_text(raw)
    except Exception:   # noqa: BLE001 - no core on the path
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("cp866" if os.name == "nt" else "latin-1", "replace")


def claude_cmd():
    """As the core: HUB_CLAUDE or claude from PATH (shutil.which finds claude.cmd on Windows). The folder of Claude is
    the hub's one: hub-up pins CLAUDE_CONFIG_DIR for its processes."""
    line = os.environ.get("HUB_CLAUDE")
    if line:
        return [line] if os.path.isfile(line) else line.split()
    found = shutil.which("claude")
    return [found] if found else None


def kill_tree(proc):
    """The process and everything it started: its process group on POSIX (it was started as a leader), taskkill /T on
    Windows. SIGTERM, a short grace, then SIGKILL for the stragglers."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=30,
                           stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        proc.wait(KILL_GRACE)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_limited(cmd, timeout, merge=True):
    """(code, text) of a command run with a time limit; the output stays in memory. Over the limit - (124, "") and the
    whole process tree killed, no orphans. None - could not start. merge=False - stderr is dropped, not read."""
    kw = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT if merge else subprocess.DEVNULL, "stdin": subprocess.DEVNULL,
          "cwd": os.path.expanduser("~")}
    if os.name != "nt":
        kw["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **kw)
    except OSError:
        return None
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        try:
            proc.communicate(timeout=5)
        except Exception:   # noqa: BLE001 - the tree is dead; whatever is left in the pipe is not needed
            pass
        return 124, ""
    return proc.returncode, text_of(out)


def get_url(text):
    m = re.search(r"^\s*url:\s*(\S+)", text or "", re.I | re.M)
    return m.group(1) if m else None


def same_server(a, b):
    """The address Claude Code shows and the catalog address are one server (query and trailing slash aside)."""
    return fingerprint({"url": a}) == fingerprint({"url": b}) if a and b else True


def mcp_get(name):
    """(code, text) of `claude mcp get <name>` - one server, never the whole list (that starts every stdio server);
    None - no claude. Claude Code refreshes an expired OAuth access of this server itself, under its own lock."""
    cmd = claude_cmd()
    if not cmd or str(name).startswith("-"):
        return None
    return run_limited(cmd + ["mcp", "get", str(name)], GET_TIMEOUT)


def parse_get(text):
    """`claude mcp get` -> connected | auth | failed | None (no such server, no answer)."""
    low = (text or "").lower()
    if not low.strip():
        return None
    if "no mcp server" in low:
        return "unknown"   # the CLI knows ~/.claude.json and plugins, not the hub catalog (sessions run --strict-mcp-config)
    m = re.search(r"status:\s*(.+)", low)
    status = m.group(1) if m else low
    # "! Connected - tools fetch failed - Request timed out": the login was taken, only the tool list was slow (load
    # right after a hub restart) - live; "failed to connect" - does not connect at all
    if "failed to connect" in status:
        return "failed"
    if "connected" in status:
        return "connected"
    if "auth" in status:
        return "auth"
    return None


# ───── Claude Code files: read only ─────

def claude_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def claude_json():
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    return os.path.join(d, ".claude.json") if d else os.path.join(os.path.expanduser("~"), ".claude.json")


def credentials():
    """The Claude Code credentials blob as a dict, read only: the macOS keychain item of this user (with a custom
    CLAUDE_CONFIG_DIR - the item named with the folder hash, as Claude Code does), otherwise .credentials.json of the
    Claude folder. Not readable - {}."""
    return creds_place()[2] or {}


def keychain_user():
    return os.environ.get("USER") or os.environ.get("LOGNAME") or ""


def creds_place():
    """(kind, where, blob): ("keychain", service, ...) or ("file", path, ...) - where Claude Code keeps its credentials
    on this machine - and what is there; blob None - not readable (never written over then)."""
    path = os.environ.get("MCP_KEEPER_CREDS")   # tests and unusual setups
    if not path and sys.platform == "darwin" and shutil.which("security"):
        home = os.environ.get("CLAUDE_CONFIG_DIR")
        service = KEYCHAIN + ("-" + hashlib.sha256(home.encode()).hexdigest()[:8] if home else "")
        r = keychain_read(service)
        if r is not None:   # None - no such item: then the file
            return ("keychain", service, r or None)
    path = path or os.path.join(claude_dir(), ".credentials.json")
    data = read_json(path)
    return ("file", path, data if isinstance(data, dict) else ({} if not os.path.exists(path) else None))


def keychain_read(service):
    """The JSON of a keychain item of this user: a dict, None - no such item (44), False - not readable."""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", service, "-a", keychain_user(), "-w"],
                           capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode == 44:
        return None
    if r.returncode != 0:
        return False
    try:
        data = json.loads(r.stdout.decode("utf-8").strip())
    except ValueError:
        return False
    return data if isinstance(data, dict) else False


def keychain_write(service, data):
    """Writes a dict as Claude Code does: the hex of its JSON (non-ASCII as \\uXXXX), through `security -i` on stdin
    when short, else as an argument (Claude Code's own way for a long item). True - written."""
    hexed = json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode().hex()
    user = keychain_user()
    try:
        if len(hexed) <= 4000:
            r = subprocess.run(["security", "-i"], capture_output=True, timeout=30,
                               input=f'add-generic-password -U -a "{user}" -s "{service}" -X "{hexed}"\n'.encode())
        else:
            r = subprocess.run(["security", "add-generic-password", "-U", "-a", user, "-s", service, "-X", hexed],
                               capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and not r.stderr.strip()


def file_write(path, data):
    """A secret file: only the owner reads it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)
    return True


def oauth_entries(blob):
    """{server name: entry} from mcpOAuth ("<name>|<hash>" keys)."""
    out = {}
    for k, v in ((blob or {}).get("mcpOAuth") or {}).items():
        if isinstance(v, dict):
            out.setdefault(str(v.get("serverName") or str(k).split("|")[0]), v)
    return out


def design_server(url):
    """A Claude Design address (https, an anthropic.com host, the /v1/design/ path), as Claude Code tells it."""
    try:
        p = urllib.parse.urlsplit(str(url or "").strip())
        host = (p.hostname or "").lower()
    except ValueError:
        return False
    return (p.scheme == "https" and (host == "anthropic.com" or host.endswith(".anthropic.com"))
            and p.path.startswith(DESIGN_PATH))


def design_entry(blob, url):
    """The login Claude Code sends to a Claude Design server, as an entry like an mcpOAuth one: its own login when that
    has the design scope, else the designOauth slot; {} - none."""
    if not design_server(url):
        return {}
    for key, scoped in (("claudeAiOauth", True), ("designOauth", False)):
        ent = (blob or {}).get(key)
        if not isinstance(ent, dict) or not (ent.get("accessToken") or ent.get("refreshToken")):
            continue
        if scoped and DESIGN_SCOPE not in (ent.get("scopes") or []):
            continue
        return {**ent, "serverUrl": url}
    return {}


# ───── Claude Design: the one login the keeper refreshes itself ─────
# Claude Code refreshes the designOauth slot only when a session uses Claude Design, 5 minutes before its end, and
# on a refused exchange (invalid_grant) it erases the slot: the next session signs in with the hub's token, which has no
# design scope - "rejected your claude.ai login (HTTP 401)". The refresh token rotates, so an exchange killed between
# the answer and the save loses the login. The keeper does the same exchange, under the same lock, ahead of the end, in
# a process nobody kills, and writes its copy of the new pair before the slot.

def design_say(text):
    print(time.strftime("%H:%M:%S"), "mcp-keeper: design:", text, flush=True)


def design_mark(slot):
    """A refresh token is known by this, never kept."""
    return hashlib.sha256(str((slot or {}).get("refreshToken") or "").encode()).hexdigest()[:16]


def backup_read():
    path = os.environ.get("MCP_KEEPER_CREDS")
    if not path and sys.platform == "darwin" and shutil.which("security"):
        r = keychain_read(DESIGN_BACKUP)
        return r if isinstance(r, dict) else None
    data = read_json((path + ".design") if path else os.path.join(HOME, "design-slot.json"))
    return data if isinstance(data, dict) else None


def backup_write(slot):
    path = os.environ.get("MCP_KEEPER_CREDS")
    if not path and sys.platform == "darwin" and shutil.which("security"):
        return keychain_write(DESIGN_BACKUP, slot)
    try:
        return file_write((path + ".design") if path else os.path.join(HOME, "design-slot.json"), slot)
    except OSError:
        return False


def slot_write(slot, was):
    """Puts the slot into Claude Code's credentials, read anew right before: only while the slot still holds the
    refresh token `was` (None - no slot), as Claude Code's own save does. True - written."""
    kind, where, blob = creds_place()
    if not isinstance(blob, dict) or blob.get("keychainOverflow"):   # not readable, or split in parts: never written
        return False
    cur = blob.get("designOauth") if isinstance(blob.get("designOauth"), dict) else {}
    if cur.get("refreshToken") != (was or {}).get("refreshToken"):
        return False
    blob = {**blob, "designOauth": slot}
    if kind == "keychain":
        return keychain_write(where, blob)
    try:
        return file_write(where, blob)
    except OSError:
        return False


def token_post(body):
    """(HTTP status, answer dict) of the token endpoint; (None, {}) - no answer. The answer stays in memory.
    curl first: it goes through an https:// proxy that breaks urllib; the body goes in its config on stdin, never in
    the command line."""
    curl = shutil.which("curl")
    if curl:
        lines = [f"header = {curl_quote(h)}" for h in ("Content-Type: application/json", "Accept: application/json",
                                                         "User-Agent: " + UA)]
        lines += [f"data = {curl_quote(json.dumps(body))}", f"url = {curl_quote(DESIGN_TOKEN_URL)}", "silent",
                  "max-redirs = 0", 'write-out = "\\n%{http_code}"', "max-time = 30"]
        try:
            r = subprocess.run([curl, "-K", "-"], input="\n".join(lines) + "\n", capture_output=True, text=True,
                               timeout=45)
            text, _, code = (r.stdout or "").rpartition("\n")
            if code.strip().isdigit() and int(code) > 0:
                try:
                    ans = json.loads(text or "{}")
                except ValueError:
                    ans = {}
                return int(code), ans if isinstance(ans, dict) else {}
        except (OSError, subprocess.SubprocessError):
            pass
    req = urllib.request.Request(DESIGN_TOKEN_URL, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except (OSError, ValueError):
        return None, {}


def design_lock(now):
    """Takes Claude Code's own design refresh lock (a folder): True - ours now. A folder older than DESIGN_LOCK_STALE
    is a dead holder's, as proper-lockfile takes it."""
    path = os.path.join(claude_dir(), DESIGN_LOCK)
    for _ in range(2):
        try:
            os.mkdir(path)
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(path) < DESIGN_LOCK_STALE:
                    return False
                os.rmdir(path)
            except OSError:
                return False
        except OSError:
            return False
    return False


def design_unlock():
    try:
        os.rmdir(os.path.join(claude_dir(), DESIGN_LOCK))
    except OSError:
        pass


def design_exchange(slot, now):
    """('ok', new slot) | ('dead', None) - the refresh token is refused (invalid_grant) | ('later', None)."""
    scopes = [s for s in slot.get("scopes") or [] if isinstance(s, str)]
    body = {"grant_type": "refresh_token", "refresh_token": slot["refreshToken"], "scope": " ".join(scopes),
            "client_id": slot.get("clientId") or DESIGN_CLIENT_ID}
    code, ans = token_post(body)
    if code in (400, 401) and str((ans or {}).get("error") or "") == "invalid_grant":
        return "dead", None
    if code != 200 or not isinstance(ans, dict) or not ans.get("access_token") or not ans.get("expires_in"):
        return "later", None
    said = [s for s in str(ans.get("scope") or "").split() if s.startswith("user:design:")]
    new = {**slot, "accessToken": ans["access_token"], "refreshToken": ans.get("refresh_token") or slot["refreshToken"],
           "expiresAt": int((wall(now) + float(ans["expires_in"])) * 1000), "scopes": said or scopes}
    return "ok", new


def design_keep(conf, now, st):
    """One step a pass: the slot and the keeper's copy of it are made the same (the newer wins), an access that ends
    within DESIGN_AHEAD (or was refused) is refreshed. At most DESIGN_FAILS failed exchanges a day; a refused refresh
    token is never tried again - then only /design-login helps, the loss is told the usual way. Returns what was done."""
    if not conf.get("design_heal"):
        return None
    mem = st.setdefault("design", {})
    blob = credentials()
    raw = slot = blob.get("designOauth") if isinstance(blob.get("designOauth"), dict) else None
    copy = backup_read()
    if slot and (not (slot.get("refreshToken") and slot.get("scopes")) or design_mark(slot) == mem.get("dead")):
        slot = None   # Claude Code erases such a slot itself: nothing to keep
    if copy and design_mark(copy) == mem.get("dead"):
        copy = None
    if not slot and not (copy and copy.get("refreshToken")):
        return None
    if slot and (not copy or (slot.get("expiresAt") or 0) >= (copy.get("expiresAt") or 0)):
        if not copy or design_mark(copy) != design_mark(slot) or copy.get("expiresAt") != slot.get("expiresAt"):
            backup_write(slot)
        use, from_copy = slot, False
    else:
        use, from_copy = copy, True   # no slot, or our copy is newer (our save of the slot failed)
    left = (use.get("expiresAt") or 0) / 1000 - wall(now)
    force = bool(mem.pop("refused", False))   # the server refused a live access last pass
    if left > DESIGN_AHEAD and not force and not from_copy:
        return None
    fails = [t for t in mem.get("fails") or [] if now - t < DAY]
    mem["fails"] = fails
    if not design_lock(now):
        return "busy"   # Claude Code is refreshing right now
    try:
        fresh = credentials().get("designOauth")
        fresh = fresh if isinstance(fresh, dict) else None
        if from_copy and design_mark(fresh) != design_mark(raw):
            return "raced"   # the slot changed meanwhile (a new /design-login): the next pass sees it
        if not from_copy and design_mark(fresh) != design_mark(use):
            return "raced"   # somebody refreshed meanwhile: the next pass sees the new pair
        if left > DESIGN_AHEAD and not force:   # our copy is newer and live: put it back, no exchange
            if slot_write(use, fresh):
                design_say("the slot is restored from the keeper's copy")
                return "restored"
            return "failed"
        if len(fails) >= DESIGN_FAILS:
            return "limit"
        said, new = design_exchange(use, now)
        if said == "dead":
            mem["dead"] = design_mark(use)
            design_say("the refresh token is refused (invalid_grant): /design-login in Claude Code is needed")
            return "dead"
        if said != "ok":
            fails.append(now)
            design_say(f"refresh failed, try {len(fails)} of {DESIGN_FAILS} today")
            return "failed"
        backup_write(new)   # first: if the slot is not written, the next pass restores it from here
        written = slot_write(new, fresh)
        design_say(("restored" if from_copy else "refreshed ahead") + (", the slot is written" if written
                   else ", the slot is not written yet: the next pass puts it from the keeper's copy"))
        return "refreshed" if written else "copied"
    finally:
        design_unlock()


def plugin_servers():
    """{plugin:<plugin>:<server>: config} - MCP servers of enabled Claude Code plugins."""
    d = claude_dir()
    on = (read_json(os.path.join(d, "settings.json")) or {}).get("enabledPlugins") or {}
    inst = (read_json(os.path.join(d, "plugins", "installed_plugins.json")) or {}).get("plugins") or {}
    out = {}
    for key, recs in inst.items() if isinstance(inst, dict) else []:
        if not on.get(key) or not isinstance(recs, list):
            continue
        for rec in recs:
            path = isinstance(rec, dict) and rec.get("installPath")
            data = read_json(os.path.join(path, ".mcp.json")) if path else None
            servers = data.get("mcpServers", data) if isinstance(data, dict) else {}
            for n, v in (servers if isinstance(servers, dict) else {}).items():
                if isinstance(v, dict):
                    out.setdefault(f"plugin:{key.split('@', 1)[0]}:{n}", v)
    return out


def fingerprint(server):
    """The same server under different names: its address (or the address in its args), else the package or the program."""
    if not isinstance(server, dict):
        return None
    clean = lambda u: re.sub(r"[?#].*$", "", re.sub(r"//[^@/]*@", "//", u.strip())).rstrip("/").lower()
    if isinstance(server.get("url"), str) and server["url"].strip():
        return clean(server["url"])
    args = [a for a in server.get("args") or [] if isinstance(a, str)]
    url = next((a for a in args if re.match(r"https?://", a)), None)
    if url:
        return clean(url)
    prog = re.sub(r"\.(exe|cmd|bat|ps1)$", "", os.path.basename(str(server.get("command") or "").replace("\\", "/")), flags=re.I).lower()
    if prog in ("npx", "uvx", "bunx", "pnpx"):
        pkg = next((a for a in args if not a.startswith("-") and a not in ("dlx", "exec")), "")
        return "pkg:" + (pkg[:pkg.rindex("@")] if pkg.rfind("@") > 0 else pkg).lower()
    return None


def duplicates():
    """[{name, plugin}] - a user server of ~/.claude.json with the address of an enabled plugin's server: Claude Code
    loads the user one, the plugin's login under plugin:... is never refreshed and sessions see "needs login".
    Not a duplicate: a name the hub catalog serves (hub.json mcp.<name>.server) - hub sessions run with
    --strict-mcp-config, never read ~/.claude.json, and core/catalog.launch_flags drops the plugin's twin in favour of
    the catalog server, so the user-scope entry hides nothing there."""
    cj = read_json(claude_json()) or {}
    catalog = (config() or {}).get("mcp")
    served = {n for n, v in (catalog.items() if isinstance(catalog, dict) else [])
              if isinstance(v, dict) and isinstance(v.get("server"), dict)}
    user = cj.get("mcpServers") if isinstance(cj.get("mcpServers"), dict) else {}
    plugins = {}
    for n, v in sorted(plugin_servers().items()):
        fp = fingerprint(v)
        if fp:
            plugins.setdefault(fp, n)
    return [{"name": n, "plugin": plugins[fingerprint(v)]} for n, v in sorted(user.items())
            if n not in served and fingerprint(v) and fingerprint(v) in plugins]


# ───── network ─────

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "[::1]")


def safe_url(url):
    """The token goes only to https (http - only to the machine itself), never to an address with a login in it."""
    try:
        p = urllib.parse.urlsplit(str(url).strip())
        host = p.hostname or ""
    except ValueError:
        return False
    if p.username or p.password or not host:
        return False
    return p.scheme == "https" or (p.scheme == "http" and host in LOCAL_HOSTS)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the Authorization header to another place: not followed, the 3xx answer is the result."""

    def redirect_request(self, *args, **kwargs):
        return None


def probe(ent):
    """Does the server take the access of the entry: True / False (401, 403) / None (cannot tell: no network, 5xx, a
    redirect, an unsafe address, no address or token). The token and the body go nowhere."""
    url, token = ent.get("serverUrl"), ent.get("accessToken")
    if not url or not token:
        return None, None
    return probe_with(url, {"Authorization": "Bearer " + token})


def probe_keyed(url, head):
    """A headers server asked with its own headers (they stay in memory)."""
    return probe_with(url, head)


def probe_with(url, auth):
    """probe() with the given login headers (a bearer token or what a headers server sends)."""
    if not url or not auth or not safe_url(url):
        return None, None
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                  "clientInfo": {"name": "hub-mcp-keeper", "version": "1"}}}).encode()
    head = {**auth, "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "User-Agent": UA}
    code = status_of(url, head, body)
    if code == 403:   # it may have gone past the machine's proxy, the way the sessions go: not a verdict yet
        proxy = proxy_for(url)
        if proxy:
            code = curl_status(url, head, body, proxy)
            if code is None or 300 <= code < 400 or code >= 500:   # the proxy way judged nothing
                return None, 403   # still "refused here" for probe_open, never "asks for a login"
    if code is None:
        return None, None
    if 300 <= code < 400:   # moved: nobody judged the login
        return None, code
    return (False if code in (401, 403) else True if code < 500 else None), code


def status_of(url, head, body):
    """The HTTP code of this initialize: urllib with the process's proxy, then without one, then curl; or None."""
    # a proxy with an https:// scheme breaks urllib - the second try goes direct
    for opener in (urllib.request.build_opener(NoRedirect), urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))):
        try:
            with opener.open(urllib.request.Request(url, data=body, headers=head), timeout=30) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code
        except Exception:   # noqa: BLE001 - network: once more without the proxy, then curl, then "cannot tell"
            continue
    return curl_status(url, head, body)   # Python on Windows may not trust a certificate curl trusts (the system store)


def curl_quote(value):
    b = chr(92)
    return '"' + str(value).replace(b, b + b).replace('"', b + '"').replace("\r", "").replace("\n", "") + '"'


def curl_status(url, head, body, proxy=None):
    """The HTTP code of the same initialize through curl (`proxy`: through this one), or None. The headers, the body and
    the proxy address go in the config on stdin (never in the command line: other processes see it); no redirects, the
    answer goes nowhere."""
    curl = shutil.which("curl")
    if not curl:
        return None
    lines = [f"header = {curl_quote(k + ': ' + v)}" for k, v in head.items()]
    lines += [f"data = {curl_quote(body.decode())}", f"url = {curl_quote(url)}", "silent", "max-redirs = 0",
              f"output = {curl_quote(os.devnull)}", 'write-out = "%{http_code}"', "max-time = 30"]
    if proxy:
        lines.append(f"proxy = {curl_quote(proxy)}")
    try:
        r = subprocess.run([curl, "-K", "-"], input="\n".join(lines) + "\n", capture_output=True, text=True, timeout=45)
    except (OSError, subprocess.SubprocessError):
        return None
    out = (r.stdout or "").strip()
    return int(out) if out.isdigit() and int(out) > 0 else None


def net_up():
    for host, port in NET_HOSTS:
        try:
            socket.create_connection((host, port), timeout=5).close()
            return True
        except OSError:
            continue
    return False


def mono():
    return time.monotonic()   # stands still while macOS sleeps


def drift():
    return time.time() - time.monotonic()   # jumps by the time of a sleep


class Calm:
    """When it last "shook": a sleep (drift jump), no network, network just back. A start counts as a shake."""

    def __init__(self):
        self.mark, self.shaken, self.down = drift(), mono(), False

    def look(self, net=True):
        """net=False - only the clock (a sleep), no TCP: the idle loop does that every step, the network - rarely."""
        d = drift()
        if d - self.mark > WAKE_JUMP:
            self.shaken = mono()
        self.mark = d
        if not net:
            return
        if not net_up():
            self.down, self.shaken = True, mono()
        elif self.down:
            self.down, self.shaken = False, mono()

    def settled(self):
        """COOLDOWN seconds of live network without sleep up to now."""
        self.look()
        return not self.down and mono() - self.shaken >= COOLDOWN

    def wait(self, at_least=0):
        """Until it is settled (True) or MAX_WAIT ran out (False: the pass does not go - a one-time login refreshed
        in the first minutes after a wake or on a shaky network may be lost)."""
        start = mono()
        while True:
            self.look()
            if mono() - start >= at_least and not self.down and mono() - self.shaken >= COOLDOWN:
                return True
            if mono() - start >= MAX_WAIT:
                return False
            time.sleep(NET_STEP)

    def steady(self, since):
        self.look()
        return not self.down and self.shaken == since


CALM = Calm()


# ───── what the hub gives to sessions ─────

def remote(server):
    """A server that logs in by OAuth over the network: an address, no program, no login headers (those log in by
    themselves; a plain header such as a client tag does not make it one)."""
    return (isinstance(server, dict) and isinstance(server.get("url"), str) and bool(server["url"].strip())
            and not server.get("command") and not keyed(server))


AUTH_HEADER = re.compile(r"auth|key|token|secret|bearer|cookie|session", re.I)


def keyed(server):
    """A server that logs in by headers: a `headersHelper` command or a login header (Authorization, an API key, a
    token) among its static `headers`; an address, no program."""
    head = server.get("headers") if isinstance(server, dict) else None
    return (isinstance(server, dict) and isinstance(server.get("url"), str) and bool(server["url"].strip())
            and not server.get("command")
            and (bool(server.get("headersHelper")) or any(AUTH_HEADER.search(str(k)) for k in (head or {})
                                                            if isinstance(head, dict))))


def header_servers(cover=False):
    """{name: server} - headers servers the hub gives to its sessions (the hub catalog and plugins); with cover - every
    server of this machine (~/.claude.json too)."""
    return {n: v for n, v in (cover_servers() if cover else hub_servers()).items() if keyed(v)}


def catalog_servers():
    catalog = (config() or {}).get("mcp")
    return {str(n): v["server"] for n, v in sorted((catalog if isinstance(catalog, dict) else {}).items())
            if isinstance(v, dict) and isinstance(v.get("server"), dict)}


def hub_servers():
    """{name: server} - the hub catalog, then servers of enabled plugins."""
    out = dict(catalog_servers())
    for n, v in sorted(plugin_servers().items()):
        out.setdefault(n, v)
    return out


def user_servers():
    """{name: server} of ~/.claude.json (user scope and every project), read only."""
    cj = read_json(claude_json()) or {}
    out = {}
    blocks = [cj.get("mcpServers")] + [p.get("mcpServers") for p in (cj.get("projects") or {}).values() if isinstance(p, dict)]
    for block in blocks:
        for n, v in sorted((block if isinstance(block, dict) else {}).items()):
            if isinstance(v, dict):
                out.setdefault(str(n), v)
    return out


def cover_servers():
    """{name: server} - every MCP server of this machine: the hub catalog, ~/.claude.json, enabled plugins; a server
    under a second name (the same address or package) once, by its first name."""
    out, prints = {}, set()
    for block in (catalog_servers(), user_servers(), plugin_servers()):
        for n, v in sorted(block.items()):
            fp = fingerprint(v)
            if n in out or (fp and fp in prints):
                continue
            out[n] = v
            if fp:
                prints.add(fp)
    return out


def local_url(url):
    try:
        return (urllib.parse.urlsplit(str(url).strip()).hostname or "") in LOCAL_HOSTS
    except ValueError:
        return False


def remote_url(server):
    """mcp-remote <https address> in a stdio server's args - its address, else None."""
    args = [a for a in (server.get("args") or []) if isinstance(a, str)] if isinstance(server, dict) else []
    if not any("mcp-remote" in a for a in args + [str(server.get("command") or "")]):
        return None
    return next((a for a in args if re.match(r"https?://", a)), None)


def header_key(server):
    """An mcp-remote server with `--header "Authorization: ..."` (or --header=...): the key rides in the header, there is
    no OAuth login to make and none stored."""
    if remote_url(server) is None:
        return False
    args = [a for a in (server.get("args") or []) if isinstance(a, str)]
    for i, a in enumerate(args):
        val = a[len("--header="):] if a.startswith("--header=") else args[i + 1] if a == "--header" and i + 1 < len(args) else None
        if val is not None and re.match(r"\s*authorization\s*:", val, re.I):
            return True
    return False


def remote_tokens(url):
    """The stored login of mcp-remote for this address: the newest <md5(url)>_tokens.json of
    <MCP_REMOTE_CONFIG_DIR or ~/.mcp-auth>/mcp-remote-*/, read only (mcp-remote and auth-keeper refresh it)."""
    base = os.environ.get("MCP_REMOTE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".mcp-auth")
    name = hashlib.md5(url.encode()).hexdigest() + "_tokens.json"
    found = glob.glob(os.path.join(glob.escape(base), "mcp-remote-*", name))
    for path in sorted(found, key=lambda p: os.path.getmtime(p), reverse=True):
        data = read_json(path)
        if isinstance(data, dict):
            exp = data.get("expires_at")
            if isinstance(exp, (int, float)) and exp:
                exp = exp / 1000 if exp > 1e11 else exp
            elif isinstance(data.get("expires_in"), (int, float)):
                exp = os.path.getmtime(path) + data["expires_in"]
            else:
                exp = 0
            return {"access": data.get("access_token"), "refresh": bool(data.get("refresh_token")), "expires": exp}
    return None


def probe_open(url):
    """Does the server answer an initialize without any login: True (2xx) / False (401: it asks for a login) / DENIED
    (403: a refusal of where the request came from, a public server gives it behind a bad network exit) / None."""
    ok, code = probe_with(url, {"User-Agent": UA})
    if ok and code and code < 300:
        return True
    return DENIED if code == 403 else False if ok is False else None


def anonymous(st, name, url):
    """probe_open() for a server without a stored login; anything but a 401 ends its row of refusals (see once_more)."""
    ok = probe_open(url) if url else None
    if ok is not False:
        st.get("refused", {}).pop(name, None)
    return ok


def once_more(st, name):
    """True - a 401 of a server that used to answer without a login was seen by one pass only: no news yet. The mark holds
    the pass that saw it first (st["at"]), so the retries of a pass are one look."""
    at = st.get("at") or 0
    return st.setdefault("refused", {}).setdefault(name, at) == at


def expand(value):
    """${VAR} and ${VAR:-default} of the environment, as Claude Code expands them in an MCP config."""
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}",
                  lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), str(value))


def helper_headers(srv):
    """(headers, why) of a headers server: its static headers plus what its headersHelper prints (a JSON object of
    strings). (None, "later") - the helper ran over its time; (None, why) - it failed. Values stay in memory."""
    head = {str(k): expand(v) for k, v in (srv.get("headers") or {}).items()} if isinstance(srv.get("headers"), dict) else {}
    cmd = srv.get("headersHelper")
    if isinstance(cmd, str) and cmd.strip():
        shell = ["cmd", "/c", cmd] if os.name == "nt" else ["/bin/sh", "-c", cmd]
        r = run_limited(shell, HELPER_TIMEOUT, merge=False)
        if not isinstance(r, tuple) or r[0] == 124:
            return None, "later"
        if r[0] != 0:
            return None, tr("why_helper", code=r[0])
        try:
            got = json.loads(r[1].strip() or "null")
        except ValueError:
            got = None
        if not isinstance(got, dict) or not got or not all(isinstance(v, str) and v for v in got.values()):
            return None, tr("why_helper_out")
        head.update({str(k): v for k, v in got.items()})
    return (head or None), (None if head else tr("why_helper_out"))


PROXY_NAMES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")


def proxy_envs():
    """Where this machine's proxy is named: the process's variables, then the env of Claude Code's settings.json (what the
    sessions' programs inherit)."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    env = (read_json(os.path.join(base, "settings.json")) or {}).get("env")
    return os.environ, env if isinstance(env, dict) else {}


def proxy_env():
    """Does this machine reach the network through a proxy."""
    return any(env.get(k) for env in proxy_envs() for k in PROXY_NAMES)


def proxy_for(url):
    """The proxy address for this server, or None: no proxy, the machine itself, or NO_PROXY names the server. The address
    may hold a password: it goes only into curl's config on stdin (curl_status), never into a log, state or a text."""
    parts = urllib.parse.urlsplit(url.strip())
    if parts.hostname in LOCAL_HOSTS:
        return None
    envs = proxy_envs()
    skip = ",".join(str(env[k]) for env in envs for k in ("NO_PROXY", "no_proxy") if env.get(k))
    if skip and urllib.request.proxy_bypass_environment(parts.netloc, {"no": skip}):
        return None
    return next((str(env[k]) for env in envs for k in PROXY_NAMES if env.get(k)), None)


def session_failed(name, hub_st):
    """A live session's Claude Code could not start this server ("Connection closed") and no live session has it up."""
    failed = False
    for s in (hub_st.get("sessions") or {}).values():
        if s.get("state") not in LIVE:
            continue
        info = s.get("info") or {}
        if name in (info.get("mcp_failed") or []):
            failed = True
        elif name in (info.get("mcp") or []):
            return False
    return failed


def failed_remote_row(name, srv, url, hub, had):
    """A stdio mcp-remote server that did not start, with the cause named (0.13.0): no --enable-proxy on a machine with a
    proxy (mcp-remote then ignores it: ConnectTimeout, "Connection closed"), else no stored login; else the login and
    the flag are in place and a reconnect may bring it back (the passes' retries do it)."""
    args = [a for a in (srv.get("args") or []) if isinstance(a, str)]
    if proxy_env() and "--enable-proxy" not in args:
        return {"state": "lost", "why": tr("why_no_proxy"), "fix": tr("fix_proxy", name=name), "unclear": True,
                "diag": "proxy"}
    tok = remote_tokens(url)
    if not tok or not (tok["access"] or tok["refresh"]):
        fix = login_fix(name, hub)
        return ({"state": "lost", "why": tr("why_wiped"), "fix": fix} if name in had
                else {"state": "first", "why": tr("why_first"), "fix": fix})
    return {"state": "later", "why": tr("why_closed")}


def session_verdict(name, hub_st, live=True):
    """What Claude Code in the hub's own sessions says about this server (their MCP status at start and at a turn):
    auth | connected | None. live - only sessions with a process (a sleeping one keeps the word of its last start)."""
    said = None
    for s in (hub_st.get("sessions") or {}).values():
        if s.get("state") == "removed" or (live and s.get("state") not in LIVE):
            continue
        info = s.get("info") or {}
        if name in (info.get("mcp_auth") or []):
            return "auth"
        if name in (info.get("mcp") or []) and name not in (info.get("mcp_failed") or []):
            said = "connected"
    return said


def served(hub_st, cover=False):
    """{name: url or None} - remote servers the hub gives to its sessions: the hub catalog (hub.json mcp.<name>.server) and
    MCP servers of plugins (plugin:<plugin>:<server>). The MCP of Claude Code outside the hub (~/.claude.json) is not
    here, and a server that runs as a program (stdio) is never here: nothing is started to look at it."""
    catalog = (config() or {}).get("mcp")
    out, prints = {}, set()
    for n, v in sorted((catalog if isinstance(catalog, dict) else {}).items()):
        srv = v.get("server") if isinstance(v, dict) else None
        if remote(srv):
            out[str(n)] = srv["url"]
        if isinstance(srv, dict) and fingerprint(srv):
            prints.add(fingerprint(srv))
    for n, v in sorted(plugin_servers().items()):
        if remote(v) and fingerprint(v) not in prints:   # the core drops the plugin's twin of a catalog server
            out.setdefault(n, v["url"])
    if cover:   # every remote server of this machine, not only what the hub gives
        have = {fingerprint({"url": u}) for u in out.values() if u}
        for n, v in sorted(cover_servers().items()):
            if remote(v) and n not in out and fingerprint(v) not in have:
                out[n] = v["url"]
    for s in (hub_st.get("sessions") or {}).values():
        for n in (s.get("info") or {}).get("mcp") or []:
            if isinstance(n, str) and n.startswith("plugin:"):
                out.setdefault(n, None)
    return out


# ───── one pass ─────

def login_fix(server, hub, catalog=None):
    """The login command: the hub's for its catalog and plugins, /mcp of Claude Code for a server only it has."""
    if catalog is not None and server not in catalog and not str(server).startswith("plugin:"):
        return tr("fix_mcp", name=server)
    return f"hub mcp login {hub} {server}"


def hub_state():
    try:
        from core import journal
        return journal.load_state(STATE)
    except Exception:   # noqa: BLE001 - no core on the path or no journal yet
        return {"sessions": {}}


def plugin_names(hub_st):
    """The plugins' MCP servers the sessions name - the only thing served() takes from the state."""
    return {n for s in (hub_st.get("sessions") or {}).values() for n in (s.get("info") or {}).get("mcp") or []
            if isinstance(n, str) and n.startswith("plugin:")}


class Watch:
    """What login_watch needs to know without loading the hub's state on every look (12 loads a minute took a quarter of
    a core on a big hub): whether the plugin channel has a new post, and the plugins' servers the sessions name."""

    def __init__(self):
        self.tail = Tail(os.path.join(STATE, "journal.jsonl"))
        self.click = True     # a post not handled yet, or it cannot be told: the state is to be loaded
        self.names = None     # as of the last load plus the events since; None - not known, load

    def look(self):
        lines = self.tail.look()
        if lines is None:
            self.click, self.names = True, None
        for line in lines or ():
            if posted(line, NAME):
                self.click = True
            elif self.names is not None and b'"session.info"' in line[:400] and b'"plugin:' in line:
                try:
                    self.names |= plugin_names({"sessions": {"": {"info": json.loads(line).get("data")}}})
                except (ValueError, AttributeError, TypeError):
                    self.names = None

    def load(self):
        """The state in full; an unreadable one (no sessions) settles nothing - the next look loads again."""
        hub_st = hub_state()
        self.names = plugin_names(hub_st) if hub_st.get("sessions") else None
        return hub_st


WATCH = Watch()


def core_view(hub_st):
    """What the core of the hub already handles itself (Flagman 1.6: the "MCP waits for a login" strip, its own sign-in).
    None - an older core, nothing is handled for us, the plugin works as before. Else {"waits": servers some live
    session waits on, "logins": servers with a sign-in of the core under way}. The sign is the function itself, not a
    key of the state: the key is absent while nobody waits."""
    try:
        from core import mcpwatch
        if not hasattr(mcpwatch, "view"):
            return None
        waits = {r["server"] for r in mcpwatch.view(hub_st)}
        active = tuple(getattr(mcpwatch, "ACTIVE", ("asked", "open", "sent")))
        logins = {a.get("server") for a in (hub_st.get("mcp_logins") or {}).values()
                  if isinstance(a, dict) and a.get("state") in active}
        return {"waits": waits, "logins": logins - {None}}
    except Exception:   # noqa: BLE001 - a state the core view cannot read: as an older core, the old way
        return None


def core_busy(hub_st):
    """Servers the core handles now (strip + sign-in), to be left to it: no alarm, no reconnect, no login of ours."""
    v = core_view(hub_st)
    return (v["waits"] | v["logins"]) if v else set()


def hub_session(st):
    """Name of the hub session (`hub mcp login` needs an existing session)."""
    return next((n for n, s in (st.get("sessions") or {}).items()
                 if s.get("kind") == "hub" and s.get("state") != "removed"), "hub")


def in_use(st):
    """{server: [sessions]} - sessions working right now (busy or asking) that have the server."""
    out = {}
    for sname, s in sorted((st.get("sessions") or {}).items()):
        if s.get("state") in ("busy", "dialog"):
            for server in (s.get("info") or {}).get("mcp") or []:
                out.setdefault(server, []).append(sname)
    return out


def verdict_of(name, url=None):
    """connected | auth | unknown | later from one `claude mcp get <name>`. unknown - Claude Code has no such server (the
    hub catalog is not ~/.claude.json) or the name there is another server (another address): its answer says nothing."""
    r = mcp_get(name)
    if not isinstance(r, tuple) or r[0] == 124:
        return "later"
    said = parse_get(r[1])
    if said in ("connected", "auth", "failed") and not same_server(get_url(r[1]), url):
        return "unknown"
    return {"connected": "connected", "auth": "auth", "unknown": "unknown"}.get(said, "later")


def refresh_busy(now):
    """Claude Code refreshes an MCP login under ~/.claude/mcp-refresh-<key>.lock: while one is fresh somebody is in the
    middle of an exchange - the plugin does not start a second Claude Code next to it (a kill or a repeat of a one-time
    refresh loses the login)."""
    root = glob.escape(claude_dir())
    for p in glob.glob(os.path.join(root, "mcp-refresh-*.lock")) + glob.glob(os.path.join(root, ".design_oauth_refresh.lock")):
        try:
            if now - os.path.getmtime(p) < LOCK_FRESH:
                return True
        except OSError:
            continue
    return False


def ask(name, ent, now, st, conf, url=None):
    """What Claude Code says about this one server (it refreshes an expired OAuth access itself, under its own lock).
    Not for a one-time login (a run killed in the middle of the exchange loses it), not when switched off. One run
    asks again a minute later if it says "needs authentication"; the answer is kept for an hour while the stored login
    does not change, so a confirming pass runs nothing. Nothing of the output is kept but the verdict."""
    if not conf["ask_claude"] or short(name) in conf["one_time"] or design_server(url):
        # Claude Design: its refresh token rotates too, and a `claude mcp get` killed in the middle of the exchange
        # erased the slot (03.12, after a night's sleep) - the keeper refreshes it itself, see design_keep
        return "later"
    rec = (st.setdefault("asked", {})).get(name)
    exp = ent.get("expiresAt") or 0
    if isinstance(rec, dict) and now - rec.get("at", 0) < ASK_EVERY and rec.get("exp") == exp:
        return rec.get("verdict") or "later"
    if refresh_busy(now):
        return "later"
    verdict = verdict_of(name, url)
    if verdict == "auth":
        time.sleep(RECHECK)
        verdict = verdict_of(name, url)
    st["asked"][name] = {"at": now, "exp": exp, "verdict": verdict}
    return verdict


def checkup(conf, now, st, hub, hub_st, only=None):
    """{servers: {name: {state, why, fix}}, logged} for what the hub gives to sessions; states: ok | lost | later | first.
    A live access is asked of the server itself (initialize); an expired one - of Claude Code, about this server only,
    and where it cannot tell (a hub catalog server) - of the hub's live sessions. A headers server - its helper runs
    and the server is asked with those headers. first - never logged in while sessions wait for it (not a loss)."""
    ignore, had, cover = conf["ignore"], set(st.get("had") or []), conf.get("cover")
    seen_open = st.get("ok_at") or {}   # without a stored login and not in `had`: it answered anonymously
    blob = credentials()
    entries = oauth_entries(blob)
    out, logged = {}, []
    catalog = set(catalog_servers()) if cover else None
    for name, url in sorted(served(hub_st, cover).items()):
        if ignored(name, ignore) or (only is not None and name not in only):
            continue
        fix = tr("fix_design") if design_server(url) else login_fix(name, hub, catalog)
        if cover and url and local_url(url):   # a server on this machine (a desktop app): nothing to log in to
            out[name] = {"state": "skip", "why": tr("why_local"), "by": "local"}
            continue
        ent = entries.get(name) or design_entry(blob, url)
        has = bool(ent.get("accessToken") or ent.get("refreshToken"))
        by = "conduit" if cover and short(name) in conf["read_only"] else "claude"
        if not has:
            if name in had:   # it was live with a stored login and the record is gone: something erased it
                out[name] = {"state": "lost", "why": tr("why_wiped"), "fix": fix, "by": by}
            elif session_verdict(name, hub_st, live=False) == "auth":   # sessions wait for a login
                # an open server (an initialize without a login is answered) has no login to make: the word of the
                # sessions comes from a failed OAuth discovery (e.g. a registration 404), not from a 401
                ok = anonymous(st, name, url)
                out[name] = ({"state": "ok", "by": "none"} if ok is True
                             else {"state": "later", "by": by} if ok == DENIED and name in seen_open
                             else {"state": "first", "why": tr("why_first"), "fix": fix, "by": by})
            elif cover and url:   # every server of the machine: one that needs no login, or one never logged in
                ok = anonymous(st, name, url)
                if ok is False and name in seen_open and once_more(st, name):
                    ok = None
                out[name] = ({"state": "ok", "by": "none"} if ok is True   # answers an initialize without a login: connected, nothing to press
                             else {"state": "first", "why": tr("why_first"), "fix": fix, "by": by} if ok is False
                             else {"state": "later", "by": by})
            continue   # never logged in and nobody waits: a login nobody made is no loss
        logged.append(name)
        lose = lambda why: {"state": "lost", "why": why, "fix": fix, "by": by}
        if by == "conduit":   # refreshed by the hub's conduit module when used: a parallel refresh kills the pair
            out[name] = read_only_row(ent, now, lose)
            continue
        expires = (ent.get("expiresAt") or 0) / 1000
        row = {"state": "later"}
        fresh = bool(ent.get("accessToken")) and alive(expires, now)
        if fresh:
            # the stored login of another address (a name that two servers share) never gets sent to this one
            ok, code = probe({**ent, "serverUrl": ent.get("serverUrl") or url}) if same_server(ent.get("serverUrl"), url) \
                else (None, None)
            if ok is False and ent.get("refreshToken") and ending(expires, now):
                fresh = False   # refused at its very end: it ran out meanwhile - the refresh way, as an expired one
            elif ok is False:
                row = {**lose(tr("why_rejected", code=code)), "rejected": True}
            elif ok:
                row = {"state": "ok"}
        if fresh:
            pass   # the server's own answer is the row
        elif ent.get("refreshToken"):
            said = ask(name, ent, now, st, conf, url)
            if said in ("unknown", "later") and not (short(name) in conf["one_time"] and said == "later" and
                                                     refresh_busy(now)):
                # Claude Code outside the hub does not know a catalog server: the word of the hub's live sessions -
                # their Claude Code refreshed this login itself, under its lock, when it connected
                # ("connected" only where Claude Code cannot tell at all: a session's word of its start may be old)
                word = session_verdict(name, hub_st)
                said = word if word == "auth" or (word and said == "unknown") else said
            row = lose(tr("why_auth")) if said == "auth" else {"state": "ok"} if said == "connected" else row
            days = (now - expires) / DAY if expires else 0
            if said == "unknown" and conf["stale_days"] and days >= conf["stale_days"]:
                row = {"state": "later", "why": tr("why_stale", days=int(days))}
        else:
            row = lose(tr("why_expired"))
        if row["state"] == "ok" and expires and not ent.get("refreshToken") and expires - wall(now) < conf["warn_days"] * DAY:
            row = lose(tr("why_expires", day=time.strftime("%d.%m", time.localtime(expires))))
        out[name] = {**row, "by": by} if cover else row
    for name, srv in sorted(header_servers(cover).items()):
        if ignored(name, ignore) or name in out or (only is not None and name not in only):
            continue
        head, why = helper_headers(srv)
        fix = tr("fix_headers", name=name) if name in catalog_servers() else tr("fix_mcp", name=name)
        if head is None:
            row = {"state": "later"} if why == "later" else {"state": "lost", "why": why, "fix": fix}
        else:
            ok, code = probe_keyed(srv["url"], head)
            row = ({"state": "lost", "why": tr("why_headers", code=code), "fix": fix, "rejected": True} if ok is False
                   else {"state": "ok"} if ok else {"state": "later"})
        out[name] = {**row, "by": "headers"} if cover else row
    if cover:
        programs(conf, now, out, logged, had, hub, catalog, only, hub_st)
    else:   # 0.3.0 rows: no holder
        for r in out.values():
            r.pop("by", None)
        rest(conf, out, hub, hub_st, only, had)
    return {"servers": out, "logged": logged, "later_all": False}


def rest(conf, out, hub, hub_st, only=None, had=()):
    """Every server the hub gives to its sessions gets a row (0.7.0): those the passes above do not look at - a program
    (stdio), a server without a login of its own, one the owner told us to ignore - by the word of the live sessions'
    Claude Code (connected / needs a login / nothing yet). Nothing is started, nothing is asked of a server here."""
    given, catalog = hub_servers(), set(catalog_servers())
    prints = {fingerprint(v) for n, v in catalog_servers().items()}
    for name in sorted(set(given) | set(served(hub_st))):
        if name in out or (only is not None and name not in only):
            continue
        srv = given.get(name)
        if str(name).startswith("plugin:") and name not in catalog and srv and fingerprint(srv) in prints:
            continue   # the core drops the plugin's twin of a catalog server
        if ignored(name, conf["ignore"]):
            out[name] = {"state": "skip", "ignored": True}
            continue
        word = session_verdict(name, hub_st)
        program = isinstance(srv, dict) and bool(srv.get("command")) and not remote(srv)
        url = remote_url(srv) if program else None
        if url and word is None and session_failed(name, hub_st):   # mcp-remote that did not start: say why
            out[name] = failed_remote_row(name, srv, url, hub, had)
            continue
        if word == "connected":
            out[name] = {"state": "ok"}
        elif word == "auth":   # no alarm rests on a word of a session alone: the row says "lost", marked unclear
            out[name] = {"state": "lost", "why": tr("why_auth"), "unclear": True,
                         "fix": tr("fix_mcp", name=name) if program else login_fix(name, hub)}
        else:
            out[name] = {"state": "skip", "why": tr("why_no_word_program" if program else "why_no_word")}


def wall(now):
    """The clock a token's end is read by. A pass hands down `now` of its start plus the pauses it planned, while its
    probes on a slow network take far longer: an access that ran out meanwhile looked live by that `now`, the dead one
    was sent and refused (401) - a false loss. In a live pass `now` is never ahead of the clock; tests run in the future."""
    return max(now, time.time())


def alive(expires, now):
    """An access is sent only while it has a minute left by the clock (no end known: live)."""
    return not expires or expires > wall(now) + 60


def ending(expires, now):
    """A 401/403 to an access this close to its end is its end, not a loss: the refresh token is the way."""
    return bool(expires) and expires - wall(now) < ENDING


def read_only_row(ent, now, lose):
    """A login another part of the hub refreshes (conduit): a live access is asked of the server, an expired one with a
    refresh token is the normal state between uses - never asked of claude, never refreshed here."""
    expires = (ent.get("expiresAt") or 0) / 1000
    if ent.get("accessToken") and alive(expires, now):
        ok, code = probe(ent)
        if not (ok is False and ent.get("refreshToken") and ending(expires, now)):   # refused at its end: expired
            return ({**lose(tr("why_rejected", code=code)), "rejected": True} if ok is False else
                    {"state": "ok", "by": "conduit"} if ok else {"state": "later", "by": "conduit"})
    if ent.get("refreshToken"):
        return {"state": "skip", "why": tr("why_read_only"), "by": "conduit"}
    return lose(tr("why_expired"))


def programs(conf, now, out, logged, had, hub, catalog, only=None, hub_st=None):
    """cover: stdio servers - never started. mcp-remote: its stored login is read (never refreshed: mcp-remote does it
    at its start, auth-keeper ahead); the Microsoft 365 program is auth-keeper's; any other program is skipped."""
    for name, srv in sorted(cover_servers().items()):
        if name in out or ignored(name, conf["ignore"]) or not isinstance(srv, dict) or not srv.get("command") or                 (only is not None and name not in only):
            continue
        if header_key(srv):
            out[name] = {"state": "skip", "why": tr("why_header_key"), "by": "headers"}
            continue
        url = remote_url(srv)
        holder = "auth-keeper" if conf["auth_keeper"] else "mcp-remote"
        fix = login_fix(name, hub, catalog)
        if url and hub_st and session_verdict(name, hub_st) is None and session_failed(name, hub_st):
            out[name] = {**failed_remote_row(name, srv, url, hub, had), "by": holder}
            continue
        if url:
            tok = remote_tokens(url)
            if not tok or not (tok["access"] or tok["refresh"]):
                out[name] = ({"state": "lost", "why": tr("why_wiped"), "fix": fix, "by": holder} if name in had
                             else {"state": "first", "why": tr("why_first"), "fix": fix, "by": holder})
                continue
            logged.append(name)
            if tok["access"] and alive(tok["expires"], now):
                ok, code = probe_with(url, {"Authorization": "Bearer " + tok["access"]})
                if not (ok is False and tok["refresh"] and ending(tok["expires"], now)):   # refused at its end: expired
                    out[name] = ({"state": "lost", "why": tr("why_rejected", code=code), "fix": fix, "by": holder,
                                  "rejected": True} if ok is False else {"state": "ok" if ok else "later", "by": holder})
                    continue
            if tok["refresh"] and conf["auth_keeper"]:   # it refreshes 2 h ahead: expired means it did not
                out[name] = {"state": "lost", "why": tr("why_remote_expired"), "fix": fix, "by": holder}
            elif tok["refresh"]:
                out[name] = {"state": "skip", "why": tr("why_remote_later"), "by": holder}
            else:
                out[name] = {"state": "lost", "why": tr("why_expired"), "fix": fix, "by": holder}
        elif "ms-365-mcp-server" in json.dumps(srv.get("args") or []) + str(srv.get("command")):
            out[name] = {"state": "skip", "by": "auth-keeper" if conf["auth_keeper"] else "program",
                         "why": tr("why_ms365") if conf["auth_keeper"] else tr("why_program")}
        else:
            out[name] = {"state": "skip", "why": tr("why_program"), "by": "program"}


def lost(res):
    return {n: s for n, s in res["servers"].items() if s["state"] == "lost"}


def recheck_rejected(res, conf, now, st, hub, hub_st):
    """One 401/403 is no loss: the access read from the store may be the one Claude Code (or conduit) replaced a moment
    ago, a helper may have given an old header, the network may have just come back. Every server a login of which was
    refused is asked again REJECT_PAUSE later, the credentials read anew; it stays lost only if refused again. A network
    that shook in between: no verdict (the row is "later" and goes to the retries of settle)."""
    names = {n for n, s in res["servers"].items() if s["state"] == "lost" and s.get("rejected")}
    if not names:
        return res
    time.sleep(REJECT_PAUSE)
    since = CALM.shaken
    again = checkup(conf, now + REJECT_PAUSE, st, hub, hub_st, only=names)
    steady = CALM.steady(since)
    for n in names:
        row = again["servers"].get(n)
        res["servers"][n] = row if steady and row else {"state": "later", "by": res["servers"][n].get("by")}
    res["logged"] = sorted(set(res["logged"]) | set(again["logged"]))
    return res


def checked(conf, now, st, hub, hub_st, only=None):
    """checkup, and what it found refused asked once more (recheck_rejected)."""
    return recheck_rejected(checkup(conf, now, st, hub, hub_st, only=only), conf, now, st, hub, hub_st)


def confirmed(first, now, conf, st, hub, hub_st):
    """A new loss - a second pass CONFIRM_AFTER later, on a calm network: only what is lost both times. None - it shook
    in between: the pass does not count."""
    fresh = {n for n in lost(first) if not (st.get("alarms") or {}).get(n, {}).get("open")}
    if not fresh or conf.get("cover"):   # cover: the passes of the ladder confirm it, the first sign goes out now
        return first
    if not CALM.wait(CONFIRM_AFTER):
        return None
    since = CALM.shaken
    again = checkup(conf, now + CONFIRM_AFTER, st, hub, hub_st)
    if not CALM.steady(since):
        return None
    for n, s in again["servers"].items():
        if s["state"] == "lost" and n not in lost(first):
            again["servers"][n] = {"state": "later"}   # new in the second pass - the next pass confirms it
    return again


def calm_pass(conf, now, st, hub, hub_st):
    res = None
    for _ in range(TRIES):
        if not CALM.wait():
            return {"servers": {}, "later_all": True, "why": "unsettled"}
        since = CALM.shaken
        res = checked(conf, now, st, hub, hub_st)
        if CALM.steady(since):
            done = confirmed(res, now, conf, st, hub, hub_st)
            if done is not None:
                return done
    for n, s in res["servers"].items():   # it kept shaking: no verdict this time
        if s["state"] == "lost":
            res["servers"][n] = {"state": "later"}
    return res


def unclear(res):
    return sorted(n for n, s in res["servers"].items() if s["state"] in ("later", "failed"))


def settle(res, conf, now, st, hub, hub_st):
    """The view shows only live or lost (owner 28.10): a server the pass could not judge is asked again RETRIES times,
    RETRY_PAUSE apart (the core reconnects a failed one in the sessions itself). What still has no answer is shown
    lost with the reason; it is marked unclear - no alarm rests on it (it may be the network)."""
    catalog = set(catalog_servers()) if conf.get("cover") else None
    for i in range(RETRIES):
        names = unclear(res)
        if not names:
            break
        time.sleep(RETRY_PAUSE)
        again = checked(conf, now + RETRY_PAUSE * (i + 1), st, hub, hub_st, only=set(names))
        for n in names:
            if n in again["servers"]:
                res["servers"][n] = again["servers"][n]
        res["logged"] = sorted(set(res["logged"]) | set(again["logged"]))
    for n in unclear(res):
        s = res["servers"][n]
        why = tr("why_unclear", tries=RETRIES + 1) + ("; " + s["why"] if s.get("why") else "")
        res["servers"][n] = {**s, "state": "lost", "why": why, "unclear": True,
                             "fix": s.get("fix") or login_fix(n, hub, catalog)}
    return res


def looked_at(name, conf):
    """cover: a server refreshed by someone else (conduit) is only shown in the view: no alarm, no reconnect."""
    return bool(conf["cover"]) and short(name) in conf["read_only"]


def remember(st, key, names, now, doubt, every=DAY):
    """told - what hangs at the owner now, told_at - when it was said. Say - if a name was not said for `every`; lift -
    when every said name is out of doubt (proven live or gone). Returns "tell" | "resolve" | None."""
    told, at = list(st.get(key) or []), st.setdefault(key + "_at", {})
    for n in told:
        at.setdefault(n, now)
    for n in [n for n in at if n not in names and (n not in doubt or now - at[n] >= DAY)]:
        del at[n]
    st[key] = sorted(set(names) | {n for n in told if n in at})
    if names and [n for n in names if now - at.get(n, -every) >= every]:
        for n in names:
            at[n] = now
        return "tell"
    return "resolve" if told and not st[key] else None


def alarms_step(st, servers, bad, conf, now, hold):
    """One alarm per server a day, kept in the state file: a server lost stays "open" until a pass sees it live; a loss
    again within a day of its last alarm is not told; the plugin as a whole says at most `max_alarms` messages a day,
    the rest waits for room. Returns (servers to tell in this message, the card is to be lifted)."""
    al = st.setdefault("alarms", {})
    st["sent"] = sent = [t for t in st.get("sent") or [] if now - t < DAY]
    hanging = lambda: any(a.get("open") and a.get("told") for a in al.values())
    before = hanging()
    for n, a in al.items():
        if a.get("open") and n not in bad and (n not in servers or servers[n]["state"] == "ok"):
            a["open"] = False   # proven live (a server in doubt keeps its alarm)
    for n in [n for n, a in al.items() if not a.get("open") and now - a.get("at", 0) >= DAY]:
        del al[n]
    fresh = []
    for n in sorted(bad):
        a = al.get(n) or {}
        if a.get("open"):
            continue
        if "at" in a and now - a["at"] < DAY:
            al[n] = {"open": True, "told": False, "at": a["at"]}   # lost again within a day: quiet
        else:
            fresh.append(n)
    told = []
    if fresh and not hold and len(sent) < conf["max_alarms"]:
        sent.append(now)
        told = fresh
        for n in told:
            al[n] = {"open": True, "told": True, "at": now}
    return told, before and not hanging()


MAX_TRACES = 20
KINDS = ("claude", "server")


def processes(server):
    """[{pid, started, kind}] - processes of Claude Code and of this MCP server now: kept in the plugin state when a
    one-time login is lost, to find later who refreshed it. Never the command line: only who, since when, what kind."""
    word = short(server)
    rows = []
    try:
        if os.name == "nt":
            r = subprocess.run(["powershell", "-NoProfile", "-Command",
                                "Get-CimInstance Win32_Process | Select-Object ProcessId,CreationDate,CommandLine "
                                "| ConvertTo-Json -Compress"], capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
            data = json.loads(text_of(r.stdout) or "[]")
            for p in data if isinstance(data, list) else [data]:
                rows.append((p.get("ProcessId"), str(p.get("CreationDate") or ""), p.get("CommandLine") or ""))
        else:
            r = subprocess.run(["ps", "-axww", "-o", "pid=,lstart=,command="], capture_output=True, timeout=60,
                               stdin=subprocess.DEVNULL)
            for line in text_of(r.stdout).splitlines():
                m = re.match(r"\s*(\d+)\s+(\S+\s+\S+\s+\d+\s+[\d:]+\s+\d+)\s+(.*)$", line)
                if m:
                    rows.append((int(m.group(1)), m.group(2), m.group(3)))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    out = []
    for pid, started, cmd in rows:
        low = cmd.lower()
        kind = ("claude" if re.search(r"(^|[\\/ ])claude(\.exe|\.cmd)?( |$)", low)
                else "server" if word in low or "mcp-remote" in low else None)
        if kind and pid != os.getpid():
            out.append({"pid": pid, "started": started, "kind": kind})
    return out[:40]


def order(bad, conf, use, ok_at):
    """Most important first: one-time logins (lost for good), servers sessions use right now, the ones live most
    recently."""
    return sorted(bad, key=lambda n: (short(n) not in conf["one_time"], n not in use, -float(ok_at.get(n) or 0), n))


def message(bad, dups, conf, use, ok_at):
    lines = []
    if bad:
        names = order(bad, conf, use, ok_at)
        lines += [tr("lost", names=", ".join(names))]
        lines += [tr("lost_line", name=n, why=bad[n]["why"], fix=bad[n]["fix"]) for n in names]
    if dups:
        lines += [tr("dup", names=", ".join(d["name"] for d in dups))] + [tr("dup_line", **d) for d in dups]
    return "\n".join(lines)


# ───── status and cleaning ─────

def status_path():
    """status.json next to the plugin: the page reads it from /ext/<plugin>/status.json (no-cache)."""
    return os.environ.get("MCP_KEEPER_STATUS") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "status.json")


def clean_status(data):
    """The view's data as a whitelist: per server a state and the time it was last live - nothing else, whatever an
    older version wrote there."""
    if not isinstance(data, dict):
        return None
    num = lambda x: x if isinstance(x, (int, float)) and not isinstance(x, bool) else None
    rows = {}
    for n, r in (data.get("servers") if isinstance(data.get("servers"), dict) else {}).items():
        if isinstance(r, dict) and r.get("state") in STATES:
            why = r.get("why") if isinstance(r.get("why"), str) and len(r["why"]) <= 160 and "://" not in r["why"] else None
            if r["state"] in ("later", "failed"):   # before 0.6.0: the view shows only live or lost
                why = tr("why_unclear", tries=RETRIES + 1) + ("; " + why if why else "")
            title = r.get("title") if isinstance(r.get("title"), str) and 0 < len(r["title"]) <= 60 else human(n)
            rows[str(n)] = {"state": "lost" if r["state"] in ("later", "failed") else r["state"], "title": title,
                            **({"ok_at": num(r.get("ok_at"))} if num(r.get("ok_at")) else {}),
                            **({"why": why} if why else {}), **({"by": r["by"]} if r.get("by") in HOLDERS else {}),
                            **({"can_switch": True} if r.get("can_switch") is True else {}),
                            **({"account": r["account"]} if r.get("account") in ACCOUNTS else {}),
                            **({"no_account": True} if r.get("no_account") is True else {}),
                            **({"ignored": True} if r.get("ignored") is True else {}),
                            **({"can_remove": r["can_remove"]} if r.get("can_remove") in ("user", "plugin") else {}),
                            **({"plugin": r["plugin"]} if r.get("can_remove") == "plugin" and isinstance(r.get("plugin"), str)
                               and 0 < len(r["plugin"]) <= 60 else {})}
    return {"v": 1, "at": num(data.get("at")) or 0, "every": num(data.get("every")) or EVERY, "servers": rows}


def write_status(st):
    """The view's data - from the plugin state (a market update replaces the folder: rewritten at start too), with what
    the owner started from the view on top (a reconnect, another login, an add, a removal)."""
    if not st.get("status"):
        return
    out = {**{k: v for k, v in st["status"].items() if k != "auto"},   # "auto" of a state before 0.14.0
           "servers": {n: dict(r) for n, r in st["status"]["servers"].items()}}
    now = time.time()
    for n, r in ((read_json(login_path()) or {}).get("rows") or {}).items():
        shown = SWITCH_SHOW if isinstance(r, dict) and r.get("act") == "switch" else LOGIN_SHOW
        if n in out["servers"] and isinstance(r, dict) and r.get("act") in ("reconnect", "switch") and \
                now - (r.get("at") or 0) < shown:   # a login row of a version before 0.14.0 is not shown
            why = r.get("why") if isinstance(r.get("why"), str) and "://" not in r["why"] else None
            out["servers"][n]["login"] = {"state": r.get("state"), "at": r.get("at"), **({"why": why[:160]} if why else {}),
                                          "act": r["act"]}
    login = read_json(login_path()) or {}
    add = login.get("add")
    if isinstance(add, dict) and add.get("state") in ("done", "fail") and now - (add.get("at") or 0) < ADD_SHOW:
        why = add.get("why") if isinstance(add.get("why"), str) and "://" not in add["why"] else None
        out["add"] = {"state": add["state"], "name": str(add.get("name"))[:60], "at": add.get("at"),
                      **({"why": why[:160]} if why else {})}
    gone = login.get("removed")
    if isinstance(gone, dict) and gone.get("state") in ("done", "fail") and now - (gone.get("at") or 0) < ADD_SHOW:
        why = gone.get("why") if isinstance(gone.get("why"), str) and "://" not in gone["why"] else None
        out["remove"] = {"state": gone["state"], "name": str(gone.get("name"))[:60], "at": gone.get("at"),
                         **({"why": why[:160]} if why else {}),
                         **({"plugin": gone["plugin"][:60]} if isinstance(gone.get("plugin"), str) else {})}
    write_json(status_path(), out)


def start_clean():
    """At start: what 0.1.x kept goes away - the raw `claude mcp list` output and its lock, command lines of processes,
    free-form rows of the status; the old "told" lists become alarms (one hanging at the owner stays hanging)."""
    for name in ("list.out", "list.lock.json"):
        try:
            os.unlink(os.path.join(HOME, name))
        except OSError:
            pass
    st = load_state()
    for t in (st.get("traces") or {}).values():
        if isinstance(t, dict):
            t["processes"] = [{k: p[k] for k in ("pid", "started", "kind") if k in p}
                              for p in t.get("processes") or [] if isinstance(p, dict)]
    al = st.setdefault("alarms", {})
    old_at = st.get("told_at") if isinstance(st.get("told_at"), dict) else {}
    for n in st.pop("told", None) or []:
        al.setdefault(n, {"open": True, "told": True, "at": old_at.get(n) or 0})
    for k in ("told_at", "told_first", "told_first_at", "split"):
        st.pop(k, None)
    clean = clean_status(st.get("status"))
    st.pop("status", None)
    if clean:
        st["status"] = clean
    save_state(st)
    old = clean_status(read_json(status_path()))
    if old:
        write_json(status_path(), old)


def account_kind(srv, logged):
    """What the "account" of a server is (0.7.3): "oauth" - a login stored by Claude Code; "ms365" / "workiq" - a program
    with a login of its own; "key" - a key in the server's headers or environment; "none" - a server without any login
    (a local program, public docs); None - the definition is unknown."""
    if logged:
        return "oauth"
    if not isinstance(srv, dict):
        return None
    if srv.get("command"):
        text = json.dumps(srv.get("args") or []) + " " + str(srv.get("command"))
        env = srv.get("env") if isinstance(srv.get("env"), dict) else {}
        return ("ms365" if "ms-365-mcp-server" in text else "workiq" if "@microsoft/workiq" in text else
                "key" if any(AUTH_HEADER.search(str(k)) for k in env) else "none")
    if keyed(srv):
        return "key"
    return "none" if srv.get("url") else None


def view_row(n, s, ok_at, logged=(), servers=None, core=()):
    """One row of the view: the state, the name for a person (title), what can be pressed. can_switch - a connected
    server with an account: another one can be connected (a terminal, see open_terminal, what it runs depends on the
    kind - `account`); no_account - a server without any: nothing to switch, the row says why."""
    kind = None
    if s["state"] == "ok" and not s.get("ignored"):   # a server not connected has no "another account" yet
        kind = account_kind((cover_servers() if servers is None else servers).get(n), n in logged)
    return {"state": s["state"], "ok_at": ok_at.get(n), "title": human(n),
            **({"why": s["why"]} if s.get("why") else {}), **({"by": s["by"]} if s.get("by") else {}),
            **({"core_wait": True} if n in core and s["state"] in ("lost", "first") else {}),
            **({"can_switch": True, "account": kind} if s["state"] == "ok" and kind in ACCOUNTS else {}),
            **({"no_account": True} if kind == "none" else {}),
            **({"ignored": True} if s.get("ignored") else {}),
            **removal_fields(n)}


def post_status(st, res, conf, now, hub_st=None):
    """Rows for the view (status.json) every pass; one human line to the plugin channel when the picture changed."""
    ok_at = st.setdefault("ok_at", {})
    core = core_busy(hub_st if hub_st is not None else hub_state())
    rows = {n: view_row(n, s, ok_at, res.get("logged") or (), core=core) for n, s in sorted(res["servers"].items())}
    st["status"] = {"v": 1, "at": now, "every": conf["every"] / 60, "servers": rows}
    write_status(st)
    count = lambda *states: sum(r["state"] in states for r in rows.values())
    first = count("first")
    head = tr("status_first" if first else "status", ok=count("ok"), bad=count("lost"), first=first)
    if head == st.get("posted"):
        return False
    put("ext.post", {"plugin": NAME, "text": head})
    st["posted"], st["posted_at"] = head, now
    return True


# ───── the view's buttons ─────
# A button posts "<act> <server>" to the plugin channel (hub.postFeed: the owner's word); this process does what the owner
# would do in a terminal. No sign-in here: the core's strip has it (Plugin API 1.31).

RECHECK_NOW = threading.Event()   # a server was added or removed: the next pass does not wait for its time


def login_path():
    return os.path.join(HOME, "login.json")


def hub_bin():
    """bin/hub of the hub this process belongs to (next to the core package it imports); None if it is not there."""
    try:
        import core
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(core.__file__))), "bin", "hub")
        return path if os.path.isfile(path) else None
    except Exception:   # noqa: BLE001 - no core on the path
        return None


def login_session(hub_st, server):
    """The session whose folder holds the server's login: one that has it (a live one first), else the hub's own."""
    best = None
    for name, s in sorted((hub_st.get("sessions") or {}).items()):
        if s.get("state") == "removed":
            continue
        info = s.get("info") or {}
        if server in (info.get("mcp") or []) or server in (info.get("mcp_auth") or []):
            rank = 0 if s.get("state") in LIVE else 1
            if best is None or rank < best[0]:
                best = (rank, name)
    return best[1] if best else hub_session(hub_st)


def switch_folder(server, hub_st):
    """Where the terminal opens: the folder the hub logs this server in from (the same description, so Claude Code finds
    the server by name there), else the hub's own folder, else the home folder."""
    try:
        from core import mcplogin
        d = mcplogin.login_dir(STATE, login_session(hub_st, server), server)
        if d and os.path.isdir(d):
            return d
    except Exception:   # noqa: BLE001 - no core on the path, no such session
        pass
    hub = hub_bin()
    return os.path.dirname(os.path.dirname(hub)) if hub else os.path.expanduser("~")


SAFE_ARG = re.compile(r"[@A-Za-z0-9._/:=+-]{1,100}")   # what may stand in a script of a window: no quote, no space, no shell


def launch_terminal(folder, cmd, hint, server, env=None):
    """A terminal window in `folder` with the hint above `cmd`: one command (a list of words), several (a list of lists,
    one after another), or none (the hint alone). `env` - plain settings (never a key), set for the commands. A script
    file, not a command line: the quoting of three shells is not touched. The window is the owner's; it stays open after
    the commands end."""
    cmds = [] if not cmd else cmd if isinstance(cmd[0], list) else [cmd]
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", server)[:60]
    os.makedirs(HOME, exist_ok=True)
    text = re.sub(r"[&|<>^%\"`$\\]", " ", hint)
    env = {k: v for k, v in (env or {}).items() if SAFE_ARG.fullmatch(k) and SAFE_ARG.fullmatch(v)}
    if os.name == "nt":
        script = os.path.join(HOME, "switch-" + safe + ".cmd")
        lines = ["@echo off", "chcp 65001 >nul", 'cd /d "' + folder + '"', "echo.", "echo " + text, "echo."]
        lines += ['set "' + k + "=" + v + '"' for k, v in env.items()]
        lines += ["call " + subprocess.list2cmdline(c) for c in cmds]
        lines += ["echo.", "pause"]
        with open(script, "w", encoding="utf-8", newline="\r\n") as f:
            f.write("\n".join(lines) + "\n")
        subprocess.Popen(["cmd.exe", "/c", script], cwd=folder, close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10))
        return
    script = os.path.join(HOME, "switch-" + safe + (".command" if sys.platform == "darwin" else ".sh"))
    quote = lambda w: "'" + w.replace("'", "'\\''") + "'"
    body = "".join("export " + k + "=" + quote(v) + "\n" for k, v in env.items())
    body += "".join(" ".join(quote(w) for w in c) + "\n" for c in cmds)
    tail = "" if sys.platform == "darwin" else "echo\nprintf 'Enter to close: '; read _\n"
    with open(script, "w", encoding="utf-8", newline="\n") as f:
        f.write("#!/bin/sh\ncd " + quote(folder) + " || exit 1\necho\necho " + quote(text.replace("'", " ")) +
                "\necho\n" + body + tail)
    os.chmod(script, 0o755)
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-a", "Terminal", script], close_fds=True)
        return
    term = shutil.which("x-terminal-emulator") or shutil.which("gnome-terminal") or shutil.which("xterm")
    if not term:
        raise OSError("no terminal")
    subprocess.Popen([term, "-e", "sh", script], close_fds=True)


def program_login(kind, srv):
    """([sign-out command, login command], env) of a program with a login of its own, from the hub's own description of
    the server (words only; an unusual word - a key among the arguments - refuses); None - no such program here."""
    if not isinstance(srv, dict) or not srv.get("command"):
        return None
    args = [a for a in (srv.get("args") or []) if isinstance(a, str)]
    if len(args) != len(srv.get("args") or []) or not all(SAFE_ARG.fullmatch(a) and not AUTH_HEADER.search(a) for a in args):
        return None
    cmd = str(srv["command"])
    if not shutil.which(cmd) and not os.path.isfile(cmd):
        return None
    if kind == "ms365":   # @softeria/ms-365-mcp-server: --logout, then --login (a device code); the same words as the server
        cmds = [[cmd] + args + ["--logout"], [cmd] + args + ["--login"]]
    elif kind == "workiq":   # @microsoft/workiq: `auth logout`, `auth login` (the Windows account or a page of Microsoft)
        base = args[:args.index("mcp")] if "mcp" in args else args
        cmds = [[cmd] + base + ["auth", "logout"], [cmd] + base + ["auth", "login"]]
    else:
        return None
    env = srv.get("env") if isinstance(srv.get("env"), dict) else {}
    return cmds, {k: v for k, v in env.items() if isinstance(v, str) and not AUTH_HEADER.search(str(k))}


def open_terminal(server, hub_st, now, opener=None, kind=None):
    """Another login (0.7.0, per kind 0.7.3): a connected server is not switched by the plugin - the login of
    Claude Code is not ours to write, a key is not ours to read, and the hub has no command for either. The owner's click
    opens a terminal window; what it holds depends on `kind` (account_kind):
    oauth - `claude` (/mcp -> the server -> Clear authentication -> Authenticate, in the browser the other account);
    ms365 / workiq - the server's own program signs out and logs in again; key - only the words for a person (a new key
    comes from the service, the hub changes it on a word in the chat; nothing is written here). -> the login-file row."""
    folder, env = None, None
    if kind == "key":
        cmd, hint = [], tr("switch_hint_key", name=human(server))
    elif kind in ("ms365", "workiq"):
        found = program_login(kind, cover_servers().get(server))
        if not found:
            return {"state": "fail", "act": "switch", "at": now, "why": tr("switch_no_program")}
        (cmd, env), hint, folder = found, tr("switch_hint_program", name=human(server)), os.path.expanduser("~")
    else:
        cmd = claude_cmd()
        if not cmd:
            return {"state": "fail", "act": "switch", "at": now, "why": tr("switch_noclaude")}
        hint = tr("switch_hint", name=human(server))
    try:
        (opener or launch_terminal)(folder or switch_folder(server, hub_st), cmd, hint, server,
                                    **({"env": env} if env else {}))
    except OSError:
        return {"state": "fail", "act": "switch", "at": now, "why": tr("switch_failed")}
    print(time.strftime("%H:%M:%S"), "mcp-keeper: terminal for another login:", server, kind or "oauth", flush=True)
    return {"state": "done", "act": "switch", "at": now}


ADD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
ADD_URL = re.compile(r"https?://[A-Za-z0-9.\[\]:-]{1,200}(?:/[A-Za-z0-9._~%+/-]{0,200})?")   # no login, query or fragment: a key hides there
ADD_RUN = 60              # `claude mcp add` - limit, seconds
IMPORT_RUN = 40           # `hub tools import mcp` - limit, seconds
IMPORT_TRIES = 4          # the hub's settings file is written by another process in that minute: the import is tried again
IMPORT_PAUSE = 5          # seconds between those tries
BUSY = re.compile(r"PermissionError|WinError (?:5|32)|Access is denied|used by another process|Permission denied|EBUSY|"
                  r"resource busy|locked", re.I)
ADD_SHOW = 3600           # the result of an add stays under the table this long
PLUGIN_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,59}@[A-Za-z0-9][A-Za-z0-9_.-]{0,59}")


def removal(name):
    """Remove (0.11.0): ("user", name, None) - a server of ~/.claude.json (user scope) that only this machine has; ("plugin",
    <plugin>@<market>, <plugin>) - a server of an enabled Claude Code plugin installed for the user (the whole plugin
    goes); None - no button: a hub catalog server (the hub owns it), a project one, one another part of the hub refreshes
    (read only), anything that is not in the sources."""
    name = str(name)
    if name.startswith("plugin:"):
        plugin = name.split(":", 2)[1]
        if name not in plugin_servers():
            return None
        d = claude_dir()
        inst = (read_json(os.path.join(d, "plugins", "installed_plugins.json")) or {}).get("plugins") or {}
        for key, recs in inst.items() if isinstance(inst, dict) else []:
            if key.split("@", 1)[0] == plugin and PLUGIN_KEY.fullmatch(key) and isinstance(recs, list) and \
                    any(isinstance(r, dict) and r.get("scope") == "user" for r in recs):
                return "plugin", key, plugin
        return None
    cj = read_json(claude_json()) or {}
    top = cj.get("mcpServers") if isinstance(cj.get("mcpServers"), dict) else {}
    if not ADD_NAME.fullmatch(name) or not isinstance(top.get(name), dict) or name in catalog_servers() or \
            short(name) in settings()["read_only"]:
        return None
    if any(isinstance(p, dict) and isinstance(p.get("mcpServers"), dict) and name in p["mcpServers"]
           for p in (cj.get("projects") or {}).values()):
        return None   # the same name in a project: `-s user` would leave the picture half done
    return "user", name, None


def removal_fields(name):
    plan = removal(name)
    return {"can_remove": plan[0], **({"plugin": plan[2]} if plan[2] else {})} if plan else {}


def remove_server(name, now, run=None):
    """The "Remove" button: `claude mcp remove -s user <name>` or `claude plugin uninstall -s user <plugin>@<market>` and
    nothing else, then the source is read again - Claude Code said ok and the server is still there is a failure. The row
    of the table goes away; the next pass does not bring it back, because it reads the same sources. -> the removed row."""
    run = run or run_limited
    plan = removal(name)
    fail = lambda why: {"state": "fail", "name": name[:60], "at": now, "why": why,
                        **({"plugin": plan[2]} if plan and plan[2] else {})}
    if not plan:
        return fail(tr("remove_unknown"))
    claude = claude_cmd()
    if not claude:
        return fail(tr("remove_noclaude"))
    kind, target, plugin = plan
    got = run(claude + (["plugin", "uninstall", "-s", "user", target] if kind == "plugin" else
                        ["mcp", "remove", "-s", "user", target]), ADD_RUN)
    if got is None or got[0] != 0:
        return fail(tr("remove_failed") + (": " + last_line(got[1]) if got and last_line(got[1]) else ""))
    if name in cover_servers() or name in plugin_servers() or name in user_servers():
        return fail(tr("remove_still"))
    print(time.strftime("%H:%M:%S"), "mcp-keeper: removed", name, flush=True)
    return {"state": "done", "name": name[:60], "at": now, **({"plugin": plugin} if plugin else {})}


def last_line(out, size=160):
    lines = [x.strip() for x in str(out).splitlines() if x.strip() and "://" not in x]
    return lines[-1][:size] if lines else ""


def in_catalog(url):
    """Is a server with this address in the hub catalog (hub.json) - the import is done, whoever did it."""
    return fingerprint({"url": url}) in {fingerprint(v) for v in catalog_servers().values()}


def add_server(name, url, hub_st, now, run=None):
    """Add MCP (0.8.0), the standard way and nothing else: `claude mcp add --transport http -s user <name> <address>`, then
    `hub tools import mcp <name> --about <name>` (the hub copies the entry into its catalog), then the same login as the
    "Log in" button. The owner types a name and an address (the service gives them), never a key: an address with a login,
    a key or a query in it is refused, so nothing secret reaches ~/.claude.json or hub.json from here. A name or address
    that is already there is refused. The import failed - the entry just added is taken back. -> the add row."""
    run = run or run_limited
    fail = lambda why: {"state": "fail", "name": name, "at": now, "why": why}
    if not ADD_NAME.fullmatch(name):
        return fail(tr("add_bad_name"))
    if not ADD_URL.fullmatch(url) or not safe_url(url):
        return fail(tr("add_bad_url"))
    have = {**catalog_servers(), **hub_servers(), **user_servers()}
    if name.lower() in {n.lower() for n in have} or fingerprint({"url": url}) in {fingerprint(v) for v in have.values()}:
        return fail(tr("add_exists"))
    claude, hub = claude_cmd(), hub_bin()
    if not claude:
        return fail(tr("add_noclaude"))
    if not hub:
        return fail(tr("login_nohub"))
    got = run(claude + ["mcp", "add", "--transport", "http", "-s", "user", name, url], ADD_RUN)
    if got is None or got[0] != 0:
        return fail(tr("add_claude_failed") + (": " + last_line(got[1]) if got and last_line(got[1]) else ""))
    busy = False
    for i in range(IMPORT_TRIES):
        got = run([sys.executable, hub, "tools", "import", "mcp", name, "--about", human(name)], IMPORT_RUN)
        if got is not None and got[0] == 0 or in_catalog(url):   # taken, or the hub itself put it there meanwhile
            break
        busy = bool(got) and bool(BUSY.search(str(got[1])))
        if not busy:
            break
        if i < IMPORT_TRIES - 1:
            time.sleep(IMPORT_PAUSE)
    else:
        got = None
    if not (got is not None and got[0] == 0 or in_catalog(url)):
        run(claude + ["mcp", "remove", "-s", "user", name], ADD_RUN)   # the entry this click made, not the owner's
        if busy:
            return fail(tr("add_hub_busy"))
        return fail(tr("add_hub_failed") + (": " + last_line(got[1]) if got and last_line(got[1]) else ""))
    print(time.strftime("%H:%M:%S"), "mcp-keeper: added", name, flush=True)
    return {"state": "done", "name": name, "at": now}


CLICK = re.compile(r"(reconnect|switch|remove) (\S{1,128})|add (\S{1,64}) (\S{1,512})")


def clicks(hub_st, after, now):
    """[(seq, act, arg)] - the owner's posts of the plugin channel after seq `after`, not older than LOGIN_FRESH:
    "reconnect <server>", "switch <server>", "remove <server>", "add <name> <address>"; the second item is the highest seq
    seen. Only the owner's word counts (a session posts there too); "login" and "auto" of a view before 0.14.0 are skipped."""
    out, top = [], after
    for p in hub_st.get("feeds", {}).get(NAME) or []:
        try:
            seq = int(str(p["id"])[1:])
        except (KeyError, ValueError):
            continue
        if seq <= after:
            continue
        top = max(top, seq)
        m = CLICK.fullmatch(str(p.get("text") or "").strip())
        if p.get("by") == "owner" and m and now - float(p.get("ts") or 0) <= LOGIN_FRESH:
            out.append((seq, "add", (m.group(3), m.group(4))) if m.group(3) else (seq, m.group(1), m.group(2)))
    return out, top


def login_step(now=None, run=None, hub_st=None, opener=None):
    """One look: run what the owner clicked in the view. True - the picture of the view changed."""
    now = now or time.time()
    data = read_json(login_path()) or {}
    rows = data.setdefault("rows", {})
    changed = False
    hub_st = hub_st if hub_st is not None else hub_state()
    found, top = clicks(hub_st, int(data.get("seen") or 0), now)
    if top != data.get("seen"):
        data["seen"] = top
        changed = True
    known = (load_state().get("status") or {}).get("servers") or {}
    switchable = {n for n, r in known.items() if r.get("can_switch")}
    checks = []
    for _, act, server in found:
        if act == "add":
            name, url = server
            data["add"] = add_server(name, url, hub_st, now, run)   # one at a time: handled in this thread
            if data["add"]["state"] == "done":
                RECHECK_NOW.set()   # the new server joins the table at the next pass; a sign-in is in the core's strip
            changed = True
            continue
        if act == "remove":
            data["removed"] = remove_server(server, now, run)
            if data["removed"]["state"] == "done":
                gone = {server} | ({n for n in known if n.startswith("plugin:%s:" % data["removed"]["plugin"])}
                                   if data["removed"].get("plugin") else set())
                st = load_state()
                for n in gone:
                    ((st.get("status") or {}).get("servers") or {}).pop(n, None)
                    rows.pop(n, None)
                save_state(st)
                RECHECK_NOW.set()
            changed = True
            continue
        if act == "reconnect":
            if server not in known:
                rows[server] = {"state": "fail", "act": "reconnect", "at": now, "why": tr("reconnect_unknown")}
            else:   # the core reconnects it where it failed or waits (core/mcpwatch reconnect_requested)
                put("mcp.reconnect_requested", {"server": server})
                print(time.strftime("%H:%M:%S"), "mcp-keeper: reconnect", server, "(view)", flush=True)
                rows[server] = {"state": "sent", "act": "reconnect", "at": now}
                checks.append(server)
            changed = True
            continue
        if server not in switchable:   # switch
            rows[server] = {"state": "fail", "act": "switch", "at": now, "why": tr("switch_unknown")}
        else:
            rows[server] = open_terminal(server, hub_st, now, opener, (known.get(server) or {}).get("account"))
        changed = True
    if changed:
        write_json(login_path(), data)
        write_status(load_state())
    for server in checks:   # after the row "sent" is written: the check writes its result over it
        after_reconnect(server)
    return changed


def after_reconnect(server):
    """The core reconnected it in the sessions: this one server is checked again (an unclear answer is asked again), its
    row of the view and of the login file say what came out."""
    if RECHECK_ASYNC:
        threading.Thread(target=recheck, args=(server,), daemon=True).start()
    else:
        recheck(server)


def recheck(server):
    try:
        time.sleep(RECONNECT_WAIT)
        with LOCK:
            conf, st, hub_st = settings(), load_state(), hub_state()
            hub, now = hub_session(hub_st), time.time()
            res = settle(checkup(conf, now, st, hub, hub_st, only={server}), conf, now, st, hub, hub_st)
            s = res["servers"].get(server)
            rows = ((st.get("status") or {}).get("servers") or {})
            if s and server in rows:
                if s["state"] == "ok":
                    st.setdefault("ok_at", {})[server] = now
                rows[server] = view_row(server, s, st.get("ok_at") or {}, res.get("logged") or (),
                                        core=core_busy(hub_st))
            save_state(st)
            data = read_json(login_path()) or {}
            data.setdefault("rows", {})[server] = {"state": "done" if s and s["state"] == "ok" else "fail",
                                                   "act": "reconnect", "at": time.time(),
                                                   **({"why": s["why"]} if s and s.get("why") else {})}
            write_json(login_path(), data)
            write_status(st)
            print(time.strftime("%H:%M:%S"), "mcp-keeper: after reconnect", server, "-", s["state"] if s else "-",
                  flush=True)
    except Exception as e:   # noqa: BLE001 - a click must not take the process down
        print(time.strftime("%H:%M:%S"), "mcp-keeper: reconnect:", type(e).__name__, flush=True)


def fresh_step():
    """A server that appeared after the last pass (the hub, a session or the owner added it to the catalog,
    ~/.claude.json or a plugin) gets its row now, not at the next pass: only the new names are checked, once each.
    Not while a pass runs. True - the view changed."""
    if not LOCK.acquire(blocking=False):
        return False
    try:
        st = load_state()
        rows = (st.get("status") or {}).get("servers")
        if not isinstance(rows, dict):
            return False   # no table yet: the first pass writes it
        conf, seen = settings(), set(st.get("fresh_seen") or [])

        def look(hub_st):
            here = served(hub_st, conf.get("cover"))
            return here, {n for n in here if n not in rows and n not in seen and not ignored(n, conf["ignore"])}
        if WATCH.names is not None and not look({"sessions": {"": {"info": {"mcp": sorted(WATCH.names)}}}})[1]:
            return False
        hub_st = WATCH.load()   # a new name, or the names are not known: by the state itself
        here, new = look(hub_st)
        if not new:
            return False
        st["fresh_seen"] = sorted((seen | new) & set(here))   # asked once; a server that went away is forgotten
        hub, now = hub_session(hub_st), time.time()
        res = settle(checkup(conf, now, st, hub, hub_st, only=new), conf, now, st, hub, hub_st)
        ok_at, core = st.setdefault("ok_at", {}), core_busy(hub_st)
        for n, s in res["servers"].items():
            if s["state"] == "ok":
                ok_at[n] = now
            rows[n] = view_row(n, s, ok_at, res.get("logged") or (), core=core)
        st["had"] = sorted(set(st.get("had") or []) |
                           {n for n in res.get("logged") or () if res["servers"].get(n, {}).get("state") == "ok"})
        save_state(st)
        write_status(st)
        print(time.strftime("%H:%M:%S"), "mcp-keeper: new:", ", ".join(sorted(res["servers"])) or "-", flush=True)
        return True
    finally:
        LOCK.release()


def click_step():
    """login_step() when the plugin channel has a new post. The mark goes only after the step went through on a readable
    state: a click is not lost to a failure."""
    WATCH.look()
    if WATCH.click:
        hub_st = WATCH.load()
        login_step(hub_st=hub_st)
        WATCH.click = not hub_st.get("sessions")


def login_watch():
    fresh_at = 0.0
    while True:
        try:
            click_step()
            if time.time() - fresh_at >= FRESH_EVERY:
                fresh_at = time.time()
                fresh_step()
        except Exception as e:   # noqa: BLE001 - the view's button must not take the checking down
            print(time.strftime("%H:%M:%S"), "mcp-keeper: login:", type(e).__name__, flush=True)
        time.sleep(LOGIN_POLL)


def once(now=None):
    with LOCK:
        return one_pass(now)


def one_pass(now=None):
    conf = settings()
    st = load_state()
    hub_st = hub_state()
    hub = hub_session(hub_st)
    now = now or time.time()
    st["at"] = now
    design = {n for n, u in served(hub_st, conf["cover"]).items() if design_server(u)}
    if design and CALM.settled():   # before the check: it reads the refreshed slot
        design_keep(conf, now, st)
    res = calm_pass(conf, now, st, hub, hub_st)
    if res["later_all"]:
        save_state(st)
        put(f"ext.{NAME}.checked", {"later": True, "why": res.get("why")})
        return res
    settle(res, conf, now, st, hub, hub_st)
    servers = res["servers"]
    if any(servers.get(n, {}).get("rejected") for n in design):   # a live design access refused: refreshed next pass
        st.setdefault("design", {})["refused"] = True
    ok_at = st.setdefault("ok_at", {})
    for n, s in servers.items():
        if s["state"] == "ok":
            ok_at[n] = now
    # a login counts as "had" only on a live server: a record erased later is then told as erased
    st["had"] = sorted(set(st.get("had") or []) | {n for n in res["logged"] if servers.get(n, {}).get("state") == "ok"})
    res["dups"] = duplicates() if conf["check_duplicates"] else []
    # an alarm rests only on a clear answer, and never on a server that is only looked at
    bad = {n: s for n, s in lost(res).items() if not s.get("unclear") and not looked_at(n, conf)}
    core = core_busy(hub_st)   # what the core's strip and sign-in handle: no alarm of ours
    put(f"ext.{NAME}.checked", {"ok": sorted(n for n, s in servers.items() if s["state"] == "ok"),
                                "lost": [{"name": n, "why": s.get("why")} for n, s in sorted(bad.items())],
                                "unclear": sorted(n for n, s in servers.items() if s.get("unclear")),
                                "skip": sorted(n for n, s in servers.items() if s["state"] == "skip"),
                                "dups": res["dups"]})
    post_status(st, res, conf, now, hub_st)
    al = st.setdefault("alarms", {})
    for n in bad:   # a one-time login lost: who was running then - for finding the cause later
        if short(n) in conf["one_time"] and not al.get(n, {}).get("open"):
            traces = st.setdefault("traces", {})
            traces[n] = {"at": now, "why": bad[n].get("why"), "processes": processes(n)}
            for old in sorted(traces, key=lambda k: traces[k].get("at") or 0)[:-MAX_TRACES]:
                del traces[old]
    hold = bool(conf["quiet_until"] and now < conf["quiet_until"])
    if hold and st.get("hushed") != conf["quiet_until"]:   # quiet: the card goes, what is still lost is told after it
        if any(a.get("open") and a.get("told") for a in al.values()):
            put("owner.notify_resolved", {"id": NOTE_ID})
        for a in al.values():
            if a.get("told"):
                a["open"], a["at"] = False, 0
        st["hushed"] = conf["quiet_until"]
    use = in_use(hub_st)
    told_bad = {n: s for n, s in bad.items() if n not in core}   # the core says it itself for these: not told twice
    owner_bad = told_bad
    if conf["cover"]:   # the Hub Developer at the first sign, the owner only when it stays lost
        owner_bad = ladder(st, servers, told_bad, conf, now, hub_st, res)
    names, resolve = alarms_step(st, servers, owner_bad, conf, now, hold)
    if names:   # the owner - only a login that worked and stopped: one urgent message, the most important first
        put("owner.notify", {"id": NOTE_ID, "title": tr("title"), "topic": tr("lost_topic"),
                             "text": message({n: bad[n] for n in names}, [], conf, use, ok_at), "urgent": True,
                             "urgency": "now"})
        res["sessions"] = tell_sessions(order(names, conf, use, ok_at), use, st, now)
    elif resolve:
        put("owner.notify_resolved", {"id": NOTE_ID})
    # a duplicate blocks no work, never logged in is no loss (owner 22.10): both go to the Hub Developer, but each name once
    # (again after REMIND_DAYS while it stays so): the same list every day woke it for nothing (0.12.0, d505475)
    dups = said(st, "said_dup", sorted(d["name"] for d in res["dups"]), now)
    if dups:
        res["developer"] = developer(hub_st)
        put("message.received", {"to": res["developer"],
                                 "text": message({}, [d for d in res["dups"] if d["name"] in dups], conf, use, ok_at)})
    cause = said(st, "said_cause", sorted(n for n, s in servers.items() if s.get("diag") and n not in core), now)
    if cause:   # a cause the Hub Developer can remove itself: one exact line per server, not "a login is needed"
        res["developer"] = developer(hub_st)
        put("message.received", {"to": res["developer"], "text": "\n".join(
            [tr("proxy", lines="")] + [tr("proxy_line", name=n, why=servers[n]["why"], fix=servers[n]["fix"])
                                      for n in cause])})
    first = sorted(n for n, s in servers.items() if s["state"] == "first" and n not in core)   # the core's strip has its own
    first = said(st, "said_never", first, now)
    if first:   # the Hub Developer asks the owner for one login
        res["developer"] = developer(hub_st)
        put("message.received", {"to": res["developer"], "text": "\n".join(
            [tr("first", names=", ".join(first))] + [tr("first_line_fix", name=n, fix=servers[n].get("fix") or
                                                        login_fix(n, hub)) for n in first])})
    save_state(st)
    return res


def ladder(st, servers, bad, conf, now, hub_st, res):
    """cover: a lost login goes to the log at once (what is seen, the holder, the fix; again not within a day),
    to the owner only after `owner_after` more passes still see it lost, never one auth-keeper holds (it tells the owner
    itself). A pass that cannot tell (unclear) neither counts nor resets. Returns the servers for the owner's alarm."""
    streak, warned = st.setdefault("streak", {}), st.setdefault("dev_warned", {})
    for n in list(streak):
        if n not in bad and not (servers.get(n) or {}).get("unclear"):
            del streak[n]
    for n in list(warned):
        if (servers.get(n) or {}).get("state") in (None, "ok", "skip", "first"):
            del warned[n]
    for n in bad:
        streak[n] = streak.get(n, 0) + 1
    new = sorted(n for n in bad if now - warned.get(n, -DAY) >= DAY)
    if new:   # the first sign is not for waking anyone: a log line; the owner's alarm comes after owner_after more passes
        print(time.strftime("%H:%M:%S"), "mcp-keeper:", tr("dev", passes=conf["owner_after"]), "; ".join(
            tr("dev_line", name=n, by=bad[n].get("by") or "-", why=bad[n].get("why") or "-", fix=bad[n].get("fix") or "-")
            for n in new), flush=True)
        for n in new:
            warned[n] = now
    return {n: s for n, s in bad.items() if streak[n] > conf["owner_after"] and s.get("by") != "auth-keeper"}


def said(st, key, names, now):
    """The names not yet said to the Hub Developer (or said more than REMIND_DAYS ago); marks them said. A name stays
    remembered while it comes back within FORGET_DAYS, so a server that flaps in and out is not told again each time."""
    book = st.setdefault(key, {})
    for n in names:
        book.setdefault(n, {"at": -REMIND_DAYS * DAY})["seen"] = now
    for n in [n for n, v in book.items() if now - v.get("seen", 0) >= FORGET_DAYS * DAY]:
        del book[n]
    due = [n for n in names if now - book[n]["at"] >= REMIND_DAYS * DAY]
    for n in due:
        book[n]["at"] = now
    return due


def developer(st):
    """The Hub Developer (the core names system agents, the first one) - or the hub session."""
    sessions = st.get("sessions") or {}
    for name in st.get("system") or []:
        if (sessions.get(name) or {}).get("state") not in (None, "removed"):
            return name
    return hub_session(st)


def tell_sessions(names, use, st, now):
    """Sessions that work with a lost server right now get one line (once per loss): do not loop on its tools."""
    said = st.setdefault("sessions_told", {})
    for n in [n for n in said if n not in names]:
        del said[n]
    sent = []
    for server in names:
        for sname in use.get(server, []):
            if sname in said.get(server, []):
                continue
            put("message.received", {"to": sname, "text": tr("to_session", server=server)})
            said.setdefault(server, []).append(sname)
            sent.append(sname)
    return sent


def report(res):
    s = res.get("servers") or {}
    pick = lambda state: ", ".join(n for n, x in sorted(s.items()) if x["state"] == state) or "-"
    if res.get("later_all"):
        print(time.strftime("%H:%M:%S"), "mcp-keeper: later -", res.get("why"), flush=True)
        return
    print(time.strftime("%H:%M:%S"), "mcp-keeper: live:", pick("ok"), "| lost:", pick("lost"), "| unclear:",
          ", ".join(n for n, x in sorted(s.items()) if x.get("unclear")) or "-",
          "| first:", pick("first"), "| skip:", pick("skip"),
          "| duplicates:", ", ".join(d["name"] for d in res.get("dups") or []) or "-", flush=True)


def loop():
    start_clean()
    write_status(load_state())   # the view has its data right after a market update replaced the folder
    threading.Thread(target=login_watch, daemon=True).start()   # the view's buttons: Reconnect, Another login, Add, Delete
    if time.time() - float(load_state().get("at") or 0) >= AGAIN_AFTER:
        time.sleep(START_DELAY)
        report(once())
    while True:
        conf = settings()
        wake, net_at = time.time() + conf["every"], mono()
        while time.time() < wake and not RECHECK_NOW.is_set():   # sleep of the machine: go by the clock, not by a counter
            time.sleep(min(NET_STEP, max(1, wake - time.time())))
            due = mono() - net_at >= conf["net_every"]   # TCP to the outside - not every step
            CALM.look(net=due)
            if due:
                net_at = mono()
        RECHECK_NOW.clear()
        report(once())


def main():
    try:
        from core import catalog
        catalog.pin_claude_dir(STATE)   # run by hand: the hub's Claude folder, not a personal CLAUDE_CONFIG_DIR
    except Exception:   # noqa: BLE001
        pass
    if "--once" in sys.argv[1:]:
        start_clean()
        report(once())
        return 0
    loop()


if __name__ == "__main__":
    sys.exit(main())
