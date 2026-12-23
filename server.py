#!/usr/bin/env python3
"""iTerm Web Terminal: mobile-friendly chat-style control for local iTerm2 tabs.

iTerm 控制优先使用 iTerm2 Python API；依赖已放在 ./vendor。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP_NAME = "iTerm Web Terminal"
VERSION = "0.3.0"
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
VENDOR_DIR = BASE_DIR / "vendor"
if VENDOR_DIR.exists():
    sys.path.insert(0, str(VENDOR_DIR))

try:
    import iterm2  # type: ignore
except Exception:  # noqa: BLE001
    iterm2 = None

CONFIG_DIR = Path.home() / ".iterm-web-terminal"
TOKEN_FILE = CONFIG_DIR / "token"
LOCK_FILE = CONFIG_DIR / "login-lockout.json"
CERT_FILE = CONFIG_DIR / "cert.pem"
KEY_FILE = CONFIG_DIR / "key.pem"
STATIC_DIR = BASE_DIR / "static"

SESSION_ID_RE = re.compile(r"^[A-Fa-f0-9-]{20,64}$")
MAX_BODY = 256 * 1024
JOB_TTL_SECONDS = 30 * 60
JOB_POLL_INTERVAL = 0.7
JOB_MAX_WAIT_SECONDS = 10 * 60

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def run_osa(script: str, args: list[str] | None = None, timeout: float = 10.0) -> str:
    cmd = ["/usr/bin/osascript", "-e", script]
    if args:
        cmd.extend(args)
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "AppleScript 执行失败").strip()
        raise RuntimeError(detail)
    return proc.stdout or ""


LIST_SESSIONS_SCRIPT = r'''
on run
    set out to ""
    tell application "iTerm"
        set wi to 0
        repeat with w in windows
            set wi to wi + 1
            set ti to 0
            repeat with t in tabs of w
                set ti to ti + 1
                set si to 0
                repeat with s in sessions of t
                    set si to si + 1
                    set isProcessing to "false"
                    try
                        if is processing of s then set isProcessing to "true"
                    end try
                    set ttyName to ""
                    try
                        set ttyName to tty of s
                    end try
                    set sep to "\t"
                    set out to out & wi & sep & ti & sep & si & sep & (unique id of s) & sep & (name of s) & sep & ttyName & sep & isProcessing & linefeed
                end repeat
            end repeat
        end repeat
    end tell
    return out
end run
'''

READ_SCREEN_SCRIPT = r'''
on run argv
    set wantedId to item 1 of argv
    tell application "iTerm"
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    if (unique id of s) is wantedId then
                        return contents of s
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    error "SESSION_NOT_FOUND"
end run
'''

WRITE_SCRIPT = r'''
on run argv
    set wantedId to item 1 of argv
    set textToSend to item 2 of argv
    set addNewline to item 3 of argv
    tell application "iTerm"
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    if (unique id of s) is wantedId then
                        if addNewline is "0" then
                            write text textToSend newline NO
                        else
                            write text textToSend
                        end if
                        return "ok"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    error "SESSION_NOT_FOUND"
end run
'''

ACTIVATE_SCRIPT = r'''
on run argv
    set wantedId to item 1 of argv
    tell application "iTerm"
        activate
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    if (unique id of s) is wantedId then
                        select t
                        select s
                        return "ok"
                    end if
                end repeat
            end repeat
        end repeat
    end tell
    error "SESSION_NOT_FOUND"
end run
'''

CREATE_TAB_SCRIPT = r'''
on run
    tell application "iTerm"
        activate
        if (count of windows) = 0 then
            create window with default profile
        else
            tell current window
                create tab with default profile
            end tell
        end if
        delay 0.45
        return unique id of current session of current tab of current window
    end tell
end run
'''


SHELL_JOBS = {"zsh", "bash", "sh", "fish", "login", "-zsh", "-bash"}


def run_iterm(coro_factory, timeout: float = 12.0):
    if iterm2 is None:
        raise RuntimeError("缺少 iterm2 Python 模块，请确认 vendor 目录完整")

    async def runner(connection):
        app = await iterm2.async_get_app(connection)
        return await asyncio.wait_for(coro_factory(app, connection), timeout=timeout)

    return iterm2.run_until_complete(runner)


async def find_session(app, session_id: str):
    for window in app.windows:
        for tab in window.tabs:
            for session in tab.sessions:
                if session.session_id == session_id:
                    return session
    raise RuntimeError("SESSION_NOT_FOUND")


async def list_sessions_async(app, _connection) -> list[dict]:
    sessions: list[dict] = []
    for wi, window in enumerate(app.windows, start=1):
        for ti, tab in enumerate(window.tabs, start=1):
            for si, session in enumerate(tab.sessions, start=1):
                tty_name = ""
                job_name = ""
                cwd = ""
                hostname = ""
                for variable, target in (
                    ("tty", "tty_name"),
                    ("jobName", "job_name"),
                    ("path", "cwd"),
                    ("hostname", "hostname"),
                ):
                    try:
                        value = await session.async_get_variable(variable) or ""
                        if target == "tty_name":
                            tty_name = value
                        elif target == "job_name":
                            job_name = value
                        elif target == "cwd":
                            cwd = value
                        else:
                            hostname = value
                    except Exception:  # noqa: BLE001
                        pass
                sessions.append(
                    {
                        "window_index": wi,
                        "tab_index": ti,
                        "session_index": si,
                        "id": session.session_id,
                        "name": session.name or "未命名会话",
                        "tty": tty_name,
                        "job_name": job_name,
                        "cwd": cwd,
                        "hostname": hostname,
                        "processing": bool(job_name and job_name not in SHELL_JOBS),
                    }
                )
    return sessions


def list_sessions() -> list[dict]:
    return run_iterm(list_sessions_async, timeout=10)


async def read_screen_async(app, _connection, session_id: str) -> str:
    session = await find_session(app, session_id)
    screen = await session.async_get_screen_contents()
    lines = [screen.line(i).string for i in range(screen.number_of_lines)]
    return "\n".join(lines).replace("\r", "\n").rstrip()


def read_screen(session_id: str) -> str:
    return run_iterm(
        lambda app, conn: read_screen_async(app, conn, session_id), timeout=10
    )


async def write_session_async(
    app, _connection, session_id: str, text: str, newline: bool
) -> None:
    session = await find_session(app, session_id)
    payload = text + ("\n" if newline and not text.endswith(("\n", "\r")) else "")
    await session.async_send_text(payload)


def write_session(session_id: str, text: str, newline: bool = True) -> None:
    run_iterm(
        lambda app, conn: write_session_async(
            app, conn, session_id, text, newline
        ),
        timeout=10,
    )


async def activate_session_async(app, _connection, session_id: str) -> None:
    session = await find_session(app, session_id)
    await session.async_activate(select_tab=True, order_window_front=True)


def activate_session(session_id: str) -> None:
    run_iterm(
        lambda app, conn: activate_session_async(app, conn, session_id), timeout=10
    )


async def create_tab_async(app, connection) -> str:
    if app.current_terminal_window is not None:
        window = app.current_terminal_window
    elif app.windows:
        window = app.windows[0]
    else:
        window = await iterm2.Window.async_create(connection)
    tab = await window.async_create_tab(select=True)
    await asyncio.sleep(0.45)
    if tab is None or not tab.sessions:
        raise RuntimeError("新 Tab 创建失败")
    return tab.sessions[0].session_id


def create_tab() -> str:
    return run_iterm(create_tab_async, timeout=15)


LOGIN_PATH_CACHE: dict[str, object] = {"value": "", "expires": 0.0}
SHELL_BUILTINS = {
    "cd", "pwd", "ls", "export", "source", "alias", "unalias", "echo", "printf",
    "exit", "return", "set", "unset", "history", "mkdir", "rm", "cp", "mv", "cat",
    "grep", "tail", "head", "less", "vim", "git", "python3", "node", "npm",
}


def get_login_path() -> str:
    now = time.time()
    if LOGIN_PATH_CACHE["value"] and float(LOGIN_PATH_CACHE["expires"]) > now:
        return str(LOGIN_PATH_CACHE["value"])
    path = os.environ.get("PATH", "")
    try:
        result = subprocess.run(
            ["/bin/zsh", "-lic", "print -r -- $PATH"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
        candidate = result.stdout.strip().splitlines()[-1].strip() if result.stdout.strip() else ""
        if candidate and ":" in candidate:
            path = candidate
    except Exception:  # noqa: BLE001
        pass
    if not path:
        path = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    LOGIN_PATH_CACHE["value"] = path
    LOGIN_PATH_CACHE["expires"] = now + 300
    return path


def shell_quote_completion(text: str) -> str:
    if text and not any(ch.isspace() for ch in text):
        return text
    return shlex.quote(text)


def common_prefix(values: list[str]) -> str:
    return os.path.commonprefix(values) if values else ""


def complete_command(prefix: str) -> list[str]:
    if "/" in prefix:
        return []
    results: list[str] = []
    seen: set[str] = set()
    for name in SHELL_BUILTINS:
        if name.startswith(prefix) and name not in seen:
            seen.add(name)
            results.append(name + " ")
    for directory in get_login_path().split(":"):
        if not directory or not os.path.isdir(directory):
            continue
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entry.name.startswith(prefix) or entry.name in seen:
                        continue
                    if entry.is_file(follow_symlinks=True) and os.access(entry.path, os.X_OK):
                        seen.add(entry.name)
                        results.append(entry.name + " ")
                        if len(results) >= 80:
                            return results
        except (PermissionError, OSError):
            continue
    return results[:80]


def complete_path(token: str, cwd: str) -> list[str]:
    stripped = token
    quote = ""
    if stripped[:1] in {"'", '"'}:
        quote = stripped[0]
        stripped = stripped[1:]
    expanded = os.path.expanduser(stripped)
    if os.path.isabs(expanded):
        search_raw = expanded
    else:
        search_raw = os.path.join(cwd, expanded)

    dir_raw, base = os.path.split(search_raw)
    display_dir, _ = os.path.split(stripped)
    try:
        entries = list(os.scandir(dir_raw or cwd))
    except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
        return []

    results: list[str] = []
    for entry in entries:
        if not entry.name.startswith(base):
            continue
        prefix_dir = display_dir + "/" if display_dir else ""
        completion_core = prefix_dir + entry.name
        if stripped.startswith("~") and not display_dir:
            completion_core = "~/" + entry.name
        if quote or any(ch.isspace() for ch in completion_core):
            completion_core = shell_quote_completion(completion_core)
        suffix = "/" if entry.is_dir(follow_symlinks=True) else " "
        results.append(completion_core + suffix)
        if len(results) >= 80:
            break
    return results


def build_completion(text: str, cursor: int, cwd: str) -> dict:
    cursor = max(0, min(cursor, len(text)))
    line_start = text.rfind("\n", 0, cursor) + 1
    line_prefix = text[line_start:cursor]
    match = re.search(r"(?:^|[\s;|&])([^\s;|&]*)$", line_prefix)
    if not match:
        return {"start": cursor, "end": cursor, "prefix": "", "candidates": []}

    token = match.group(1)
    start = line_start + match.start(1)
    before = line_prefix[: match.start(1)]
    is_command_position = not before.strip() or bool(
        re.search(r"(?:^|[\s;|&])(?:sudo|exec|command|nohup)$", before.strip())
    )

    if is_command_position and "/" not in token:
        candidates = complete_command(token)
    else:
        if not cwd or not os.path.isdir(cwd):
            return {
                "start": start,
                "end": cursor,
                "prefix": token,
                "candidates": [],
                "unsupported": True,
            }
        candidates = complete_path(token, cwd)

    return {
        "start": start,
        "end": cursor,
        "prefix": token,
        "common": common_prefix(candidates),
        "candidates": candidates,
    }


def extract_job_output(screen: str, token: str) -> dict:
    begin = f"__IWT_BEGIN_{token}__"
    end_pattern = re.compile(rf"__IWT_END_{re.escape(token)}__:(-?\d+)")

    # 命令回显里也会出现一次 marker；最后一次通常是 printf 实际输出的标记。
    begin_pos = screen.rfind(begin)
    if begin_pos >= 0:
        after = screen[begin_pos + len(begin) :]
        if after.startswith("\n"):
            after = after[1:]
        match = end_pattern.search(after)
        if match:
            return {
                "status": "done",
                "output": after[: match.start()].strip("\n"),
                "exit_code": int(match.group(1)),
                "truncated": False,
            }
        return {
            "status": "running",
            "output": after.strip("\n"),
            "exit_code": None,
            "truncated": False,
        }

    match = end_pattern.search(screen)
    if match:
        return {
            "status": "done",
            "output": screen[: match.start()].strip("\n"),
            "exit_code": int(match.group(1)),
            "truncated": True,
        }

    # 长输出可能已经把开始标记挤出 iTerm 可见区域。
    return {
        "status": "running",
        "output": screen.strip("\n"),
        "exit_code": None,
        "truncated": True,
    }


def job_worker(exec_id: str, session_id: str, token: str) -> None:
    deadline = time.time() + JOB_MAX_WAIT_SECONDS
    last_error = ""
    while time.time() < deadline:
        try:
            screen = read_screen(session_id)
            parsed = extract_job_output(screen, token)
            with JOBS_LOCK:
                job = JOBS[exec_id]
                job["output"] = parsed["output"][-30000:]
                job["truncated"] = parsed["truncated"]
                job["screen"] = screen[-30000:]
                if parsed["status"] == "done":
                    job["status"] = "done"
                    job["exit_code"] = parsed["exit_code"]
                    job["finished_at"] = time.time()
                    return
        except Exception as exc:  # noqa: BLE001 - surface to web UI
            last_error = str(exc)
            if "SESSION_NOT_FOUND" in last_error:
                with JOBS_LOCK:
                    job = JOBS[exec_id]
                    job["status"] = "error"
                    job["error"] = "iTerm 会话已关闭"
                    job["finished_at"] = time.time()
                return
        time.sleep(JOB_POLL_INTERVAL)

    with JOBS_LOCK:
        job = JOBS[exec_id]
        if job["status"] == "running":
            job["status"] = "timeout"
            job["error"] = last_error or "等待结束标记超时；命令可能仍在 iTerm 中运行。"
            job["finished_at"] = time.time()


def start_execution(session_id: str, command: str) -> dict:
    if not SESSION_ID_RE.match(session_id):
        raise ValueError("无效的 iTerm 会话 ID")
    if len(command) > 16000:
        raise ValueError("命令过长（上限 16000 字符）")

    token = secrets.token_hex(6)
    exec_id = secrets.token_hex(10)
    wrapper = (
        f"printf '\\n__IWT_BEGIN_{token}__\\n'; "
        f"{command}; "
        f"__iwt_rc=$?; "
        f"printf '\\n__IWT_END_{token}__:%s\\n' \"$__iwt_rc\""
    )

    with JOBS_LOCK:
        JOBS[exec_id] = {
            "id": exec_id,
            "session_id": session_id,
            "command": command,
            "status": "starting",
            "output": "",
            "exit_code": None,
            "truncated": False,
            "error": "",
            "started_at": time.time(),
            "finished_at": None,
        }

    try:
        write_session(session_id, wrapper, newline=True)
    except Exception as exc:
        with JOBS_LOCK:
            JOBS[exec_id]["status"] = "error"
            JOBS[exec_id]["error"] = str(exc)
        raise

    with JOBS_LOCK:
        JOBS[exec_id]["status"] = "running"

    thread = threading.Thread(
        target=job_worker, args=(exec_id, session_id, token), daemon=True
    )
    thread.start()
    return JOBS[exec_id]


def cleanup_jobs() -> None:
    now = time.time()
    with JOBS_LOCK:
        expired = [
            key
            for key, job in JOBS.items()
            if job.get("finished_at") and now - job["finished_at"] > JOB_TTL_SECONDS
        ]
        for key in expired:
            JOBS.pop(key, None)


def is_preferred_lan_ip(ip: str) -> bool:
    if ip.startswith("192.168.") or ip.startswith("10."):
        return True
    if ip.startswith("172."):
        try:
            second = int(ip.split(".")[1])
            return 16 <= second <= 31
        except (IndexError, ValueError):
            return False
    return False


def get_lan_ip() -> str:
    # macOS 上 VPN/虚拟网卡可能抢占默认路由，优先取 Wi-Fi/以太网常见内网地址。
    try:
        ifaces = subprocess.run(
            ["/sbin/ifconfig", "-l"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
            check=False,
        ).stdout.split()
        candidates: list[str] = []
        for name in ifaces:
            if not (name.startswith("en") or name.startswith("bridge")):
                continue
            result = subprocess.run(
                ["/usr/sbin/ipconfig", "getifaddr", name],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
                check=False,
            )
            ip = result.stdout.strip()
            if ip and not ip.startswith("127."):
                candidates.append(ip)
        for ip in candidates:
            if is_preferred_lan_ip(ip):
                return ip
        if candidates:
            return candidates[0]
    except Exception:  # noqa: BLE001
        pass

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def certificate_covers_ip(lan_ip: str) -> bool:
    if not (CERT_FILE.exists() and KEY_FILE.exists()):
        return False
    try:
        result = subprocess.run(
            ["/usr/bin/openssl", "x509", "-in", str(CERT_FILE), "-noout", "-text"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
            check=False,
        )
        return f"IP Address:{lan_ip}" in result.stdout
    except Exception:  # noqa: BLE001
        return False


def ensure_certificate(lan_ip: str) -> bool:
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if certificate_covers_ip(lan_ip):
        return True

    alt_names = ["DNS:localhost", "IP:127.0.0.1"]
    if lan_ip and lan_ip != "127.0.0.1":
        alt_names.append(f"IP:{lan_ip}")

    cmd = [
        "/usr/bin/openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(KEY_FILE),
        "-out",
        str(CERT_FILE),
        "-days",
        "365",
        "-subj",
        "/CN=iTerm Web Terminal Local",
        "-addext",
        f"subjectAltName={','.join(alt_names)}",
    ]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        os.chmod(KEY_FILE, 0o600)
        os.chmod(CERT_FILE, 0o644)
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"HTTPS 证书生成失败，将使用 HTTP：{exc}")
        return False


def load_or_create_session_secret(rotate: bool = False) -> str:
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if TOKEN_FILE.exists() and not rotate:
        secret = TOKEN_FILE.read_text().strip()
        if secret:
            return secret
    secret = secrets.token_urlsafe(32)
    TOKEN_FILE.write_text(secret)
    os.chmod(TOKEN_FILE, 0o600)
    return secret


DEFAULT_CONFIG = {
    "password": "iterm123456",
    "session_days": 7,
}


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(
            json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.chmod(CONFIG_FILE, 0o600)
        return dict(DEFAULT_CONFIG)

    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"配置文件 config.json 格式错误：{exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("配置文件 config.json 必须是 JSON 对象")

    config = dict(DEFAULT_CONFIG)
    config.update(data)
    if not config.get("password") and not config.get("password_sha256"):
        raise RuntimeError("config.json 中必须配置 password 或 password_sha256")
    return config


def verify_password(config: dict, provided: str) -> bool:
    provided_bytes = (provided or "").encode("utf-8")
    expected_hash = str(config.get("password_sha256", "")).strip().lower()
    if expected_hash:
        actual_hash = hashlib.sha256(provided_bytes).hexdigest()
        return hmac.compare_digest(actual_hash, expected_hash)

    expected_password = str(config.get("password", ""))
    return hmac.compare_digest(provided, expected_password)


LOCK_STATE_LOCK = threading.Lock()
LOCK_FIRST_SECONDS = 5 * 60
LOCK_SECOND_SECONDS = 10 * 60


def is_loopback_ip(client_ip: str) -> bool:
    try:
        return ipaddress.ip_address(client_ip).is_loopback
    except ValueError:
        return False


def load_lock_state() -> dict:
    if not LOCK_FILE.exists():
        return {}
    try:
        data = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_lock_state(state: dict) -> None:
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_file = LOCK_FILE.with_suffix(".tmp")
    tmp_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp_file, 0o600)
    tmp_file.replace(LOCK_FILE)


def lock_status(client_ip: str) -> tuple[bool, dict]:
    with LOCK_STATE_LOCK:
        state = load_lock_state()
        record = state.get(client_ip, {})
        if record.get("permanent"):
            return True, {
                "permanent": True,
                "error": "该 IP 已被永久锁定，请在服务器上执行解锁命令。",
            }
        locked_until = float(record.get("locked_until", 0) or 0)
        if locked_until > time.time():
            remain = int(locked_until - time.time())
            return True, {
                "permanent": False,
                "retry_after": remain,
                "error": f"IP 已锁定，请 {remain // 60 + 1} 分钟后再试。",
            }
    return False, {}


def record_login_failure(client_ip: str) -> dict:
    with LOCK_STATE_LOCK:
        state = load_lock_state()
        record = state.get(client_ip, {})
        failures = int(record.get("failures", 0)) + 1
        now = time.time()
        locked_until = 0.0
        permanent = False

        if failures == 1:
            locked_until = now + LOCK_FIRST_SECONDS
            message = "密码错误 1 次，IP 已锁定 5 分钟。"
        elif failures == 2:
            locked_until = now + LOCK_SECOND_SECONDS
            message = "密码错误 2 次，IP 已锁定 10 分钟。"
        elif failures >= 3:
            permanent = True
            message = "密码错误 3 次，IP 已永久锁定。"
        else:
            message = "密码错误。"

        state[client_ip] = {
            "failures": failures,
            "locked_until": locked_until,
            "permanent": permanent,
            "updated_at": now,
        }
        save_lock_state(state)
        return {
            "locked": bool(locked_until or permanent),
            "permanent": permanent,
            "retry_after": int(locked_until - now) if locked_until else None,
            "message": message,
        }


def clear_login_failures(client_ip: str) -> None:
    with LOCK_STATE_LOCK:
        state = load_lock_state()
        if client_ip in state:
            state.pop(client_ip, None)
            save_lock_state(state)


def unlock_ip(client_ip: str | None = None, all_ips: bool = False) -> int:
    with LOCK_STATE_LOCK:
        state = load_lock_state()
        if all_ips:
            count = len(state)
            save_lock_state({})
            return count
        if client_ip and client_ip in state:
            state.pop(client_ip, None)
            save_lock_state(state)
            return 1
    return 0


def password_fingerprint(config: dict) -> str:
    if config.get("password_sha256"):
        material = "sha256:" + str(config["password_sha256"]).strip().lower()
    else:
        material = "password:" + str(config.get("password", ""))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def session_signing_key(secret: str, config: dict) -> str:
    return f"{secret}:{password_fingerprint(config)}"


def create_session_cookie(signing_key: str, days: int) -> str:
    expires = int(time.time()) + max(1, int(days)) * 86400
    signature = hmac.new(
        signing_key.encode("utf-8"), str(expires).encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{expires}.{signature}"


def valid_session_cookie(cookie_value: str, signing_key: str) -> bool:
    try:
        expires_text, signature = cookie_value.split(".", 1)
        expires = int(expires_text)
    except (ValueError, AttributeError):
        return False
    if expires < int(time.time()):
        return False
    expected = hmac.new(
        signing_key.encode("utf-8"), expires_text.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(signature, expected)


class Handler(BaseHTTPRequestHandler):
    server_version = f"ItermWebTerminal/{VERSION}"

    def log_message(self, fmt: str, *args) -> None:
        # 避免访问日志里出现 token 查询参数。
        log(f"{self.client_address[0]} {self.command} {self.path.split('?')[0]}")

    @property
    def session_secret(self) -> str:
        return self.server.session_secret  # type: ignore[attr-defined]

    @property
    def config(self) -> dict:
        return self.server.config  # type: ignore[attr-defined]

    @property
    def signing_key(self) -> str:
        return session_signing_key(self.session_secret, self.config)

    def cookie_value(self, name: str) -> str:
        cookie_header = self.headers.get("Cookie", "")
        if not cookie_header:
            return ""
        cookies = SimpleCookie()
        try:
            cookies.load(cookie_header)
        except Exception:  # noqa: BLE001
            return ""
        morsel = cookies.get(name)
        return morsel.value if morsel else ""

    def authorized(self) -> bool:
        return valid_session_cookie(
            self.cookie_value("iwt_session"), self.signing_key
        )

    def session_cookie_header(self, cookie_value: str, days: int) -> str:
        secure = "; Secure" if self.server.use_https else ""  # type: ignore[attr-defined]
        return (
            f"iwt_session={cookie_value}; Path=/; Max-Age={max(1, days) * 86400}; "
            f"HttpOnly; SameSite=Lax{secure}"
        )

    def clear_cookie_header(self) -> str:
        secure = "; Secure" if self.server.use_https else ""  # type: ignore[attr-defined]
        return f"iwt_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{secure}"

    def send_json(
        self,
        status: int,
        payload: dict | list,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, content_type: str) -> None:
        try:
            body = path.read_bytes()
        except FileNotFoundError:
            self.send_json(404, {"error": "文件不存在"})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            return self.send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")

        if path.startswith("/static/"):
            name = Path(path.removeprefix("/static/")).name
            if name == "index.html":
                return self.send_file(STATIC_DIR / name, "text/html; charset=utf-8")
            return self.send_json(404, {"error": "not found"})

        if path.startswith("/api/") and not self.authorized():
            return self.send_json(401, {"error": "未登录或会话已过期"})

        try:
            if path == "/api/health":
                return self.send_json(200, {"ok": True, "app": APP_NAME, "version": VERSION})

            if path == "/api/connect":
                lan_ip = self.server.lan_ip  # type: ignore[attr-defined]
                port = self.server.server_address[1]
                scheme = "https" if self.server.use_https else "http"  # type: ignore[attr-defined]
                return self.send_json(
                    200,
                    {
                        "lan_ip": lan_ip,
                        "port": port,
                        "https": scheme == "https",
                        "lan_url": f"{scheme}://{lan_ip}:{port}/",
                        "local_url": f"{scheme}://127.0.0.1:{port}/",
                    },
                )

            if path == "/api/sessions":
                return self.send_json(200, {"sessions": list_sessions()})

            screen_match = re.fullmatch(r"/api/sessions/([^/]+)/screen", path)
            if screen_match:
                sid = screen_match.group(1)
                if not SESSION_ID_RE.match(sid):
                    return self.send_json(400, {"error": "无效会话 ID"})
                return self.send_json(200, {"id": sid, "screen": read_screen(sid)})

            job_match = re.fullmatch(r"/api/jobs/([a-f0-9]+)", path)
            if job_match:
                cleanup_jobs()
                with JOBS_LOCK:
                    job = JOBS.get(job_match.group(1))
                    if not job:
                        return self.send_json(404, {"error": "任务不存在或已过期"})
                    return self.send_json(200, job)

            return self.send_json(404, {"error": "接口不存在"})
        except subprocess.TimeoutExpired:
            return self.send_json(504, {"error": "iTerm 响应超时"})
        except Exception as exc:  # noqa: BLE001
            return self.send_json(500, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if not path.startswith("/api/"):
            return self.send_json(404, {"error": "not found"})

        try:
            data = self.read_json()
        except Exception as exc:  # noqa: BLE001
            return self.send_json(400, {"error": f"JSON 解析失败：{exc}"})

        if path == "/api/login":
            client_ip = self.client_address[0]
            locked, lock_info = lock_status(client_ip)
            if locked:
                headers = {}
                if lock_info.get("retry_after"):
                    headers["Retry-After"] = str(lock_info["retry_after"])
                return self.send_json(429, lock_info, headers)

            config = self.config
            password = str(data.get("password", ""))
            if not verify_password(config, password):
                failure = record_login_failure(client_ip)
                status = 429 if failure.get("locked") else 401
                payload = {"error": failure["message"], **failure}
                return self.send_json(status, payload)

            clear_login_failures(client_ip)
            days = int(config.get("session_days", 7))
            cookie = create_session_cookie(self.signing_key, days)
            return self.send_json(
                200,
                {"ok": True},
                {"Set-Cookie": self.session_cookie_header(cookie, days)},
            )

        if path == "/api/logout":
            return self.send_json(
                200,
                {"ok": True},
                {"Set-Cookie": self.clear_cookie_header()},
            )

        if not self.authorized():
            return self.send_json(401, {"error": "未登录或会话已过期"})

        try:
            if path == "/api/tabs":
                sid = create_tab()
                return self.send_json(200, {"id": sid})

            complete_match = re.fullmatch(r"/api/sessions/([^/]+)/complete", path)
            if complete_match:
                sid = complete_match.group(1)
                if not SESSION_ID_RE.match(sid):
                    return self.send_json(400, {"error": "无效会话 ID"})
                text = str(data.get("text", ""))[:20000]
                try:
                    cursor = int(data.get("cursor", len(text)))
                except (TypeError, ValueError):
                    cursor = len(text)
                cwd = str(data.get("cwd", ""))
                return self.send_json(200, build_completion(text, cursor, cwd))

            activate_match = re.fullmatch(r"/api/sessions/([^/]+)/activate", path)
            if activate_match:
                sid = activate_match.group(1)
                if not SESSION_ID_RE.match(sid):
                    return self.send_json(400, {"error": "无效会话 ID"})
                activate_session(sid)
                return self.send_json(200, {"ok": True})

            exec_match = re.fullmatch(r"/api/sessions/([^/]+)/exec", path)
            if exec_match:
                sid = exec_match.group(1)
                command = str(data.get("command", ""))
                if not SESSION_ID_RE.match(sid):
                    return self.send_json(400, {"error": "无效会话 ID"})
                if not command.strip():
                    return self.send_json(400, {"error": "命令不能为空"})
                job = start_execution(sid, command)
                return self.send_json(202, {"exec_id": job["id"], "status": job["status"]})

            send_match = re.fullmatch(r"/api/sessions/([^/]+)/send", path)
            if send_match:
                sid = send_match.group(1)
                text = str(data.get("text", ""))
                newline = bool(data.get("newline", True))
                if not SESSION_ID_RE.match(sid):
                    return self.send_json(400, {"error": "无效会话 ID"})
                write_session(sid, text, newline=newline)
                return self.send_json(200, {"ok": True})

            interrupt_match = re.fullmatch(r"/api/sessions/([^/]+)/interrupt", path)
            if interrupt_match:
                sid = interrupt_match.group(1)
                if not SESSION_ID_RE.match(sid):
                    return self.send_json(400, {"error": "无效会话 ID"})
                write_session(sid, "\x03", newline=False)
                return self.send_json(200, {"ok": True})

            return self.send_json(404, {"error": "接口不存在"})
        except subprocess.TimeoutExpired:
            return self.send_json(504, {"error": "iTerm 响应超时"})
        except Exception as exc:  # noqa: BLE001
            return self.send_json(500, {"error": str(exc)})


def main() -> None:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0")
    parser.add_argument("--port", type=int, default=8787, help="监听端口，默认 8787")
    parser.add_argument("--http", action="store_true", help="不启用自签名 HTTPS")
    parser.add_argument(
        "--rotate-session-secret",
        action="store_true",
        help="使所有已登录会话失效并重新生成签名密钥",
    )
    parser.add_argument("--unlock-ip", metavar="IP", help="解除指定 IP 的登录锁定")
    parser.add_argument("--unlock-all", action="store_true", help="清空所有 IP 登录锁定")
    args = parser.parse_args()

    if args.unlock_ip or args.unlock_all:
        count = unlock_ip(args.unlock_ip, args.unlock_all)
        log(f"已解除 {count} 条锁定记录。")
        return

    config = load_config()
    secret = load_or_create_session_secret(args.rotate_session_secret)
    lan_ip = get_lan_ip()
    use_https = False if args.http else ensure_certificate(lan_ip)

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.session_secret = secret  # type: ignore[attr-defined]
    httpd.config = config  # type: ignore[attr-defined]
    httpd.lan_ip = lan_ip  # type: ignore[attr-defined]
    httpd.use_https = use_https  # type: ignore[attr-defined]

    if use_https:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(CERT_FILE, KEY_FILE)
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)

    scheme = "https" if use_https else "http"
    local_url = f"{scheme}://127.0.0.1:{args.port}/"
    lan_url = f"{scheme}://{lan_ip}:{args.port}/"

    log(f"{APP_NAME} v{VERSION}")
    log(f"登录配置：{CONFIG_FILE}")
    if str(config.get("password", "")) == "iterm123456":
        log("当前使用默认密码 iterm123456，请修改 config.json 后重启。")
    log(f"本机访问：{local_url}")
    if args.host == "0.0.0.0":
        log(f"手机访问（需同一局域网）：{lan_url}")
    log("手机首次打开自签名证书警告时，选择“显示详细信息 → 仍要访问”。")
    log("按 Ctrl-C 停止服务。")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("正在停止...")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
