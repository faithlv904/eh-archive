"""简单持久的登录鉴权模块

设计取舍（针对用户要求）：
- 不绑 IP：Clash 出口 IP 会变，绑 IP 会导致频繁掉登录
- 尽量持久：登录一次有效期 30 天，期间有操作自动续期（滑动过期）
- 简单：单用户、一个密码，密码用 PBKDF2-HMAC-SHA256 加盐存储
- 安全：HttpOnly + SameSite=Lax Cookie，token 存服务端，不写进 JS
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

AUTH_FILE = Path(__file__).resolve().parent.parent / "data" / ".auth.json"
SETUP_TOKEN_FILE = Path(__file__).resolve().parent.parent / "data" / ".setup_token"
SESSION_DAYS = 30
SESSION_SECONDS = SESSION_DAYS * 24 * 3600
COOKIE_NAME = "eh_archive_session"
PBKDF2_ROUNDS = 210_000


def _random_hex(n=32):
    return secrets.token_hex(n)


def is_configured():
    """文件存在且含有效密码 hash 才算已配置（防止文件损坏后卡死在登录页）"""
    if not AUTH_FILE.exists():
        return False
    data = _read()
    return bool(data.get("salt") and data.get("hash"))


def get_setup_token():
    """生成/读取一次性初始化令牌（未设置密码时才存在）"""
    if AUTH_FILE.exists():
        return ""
    if SETUP_TOKEN_FILE.exists():
        try:
            return SETUP_TOKEN_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    token = _random_hex(24)
    SETUP_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETUP_TOKEN_FILE.write_text(token, encoding="utf-8")
    try:
        os.chmod(SETUP_TOKEN_FILE, 0o600)
    except OSError:
        pass
    return token


def check_setup_token(token):
    expected = get_setup_token()
    return bool(expected) and hmac.compare_digest(str(token or ""), expected)


def clear_setup_token():
    try:
        SETUP_TOKEN_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def set_password(username, password):
    """首次设置/修改账号：用户名明文 + 密码 PBKDF2 加盐 hash"""
    if not username or len(username) < 2:
        raise ValueError("用户名至少 2 个字符")
    if not password or len(password) < 6:
        raise ValueError("密码至少 6 位")
    salt = _random_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ROUNDS
    ).hex()
    with _FILE_LOCK:
        data = _read()
        data["username"] = username
        data["salt"] = salt
        data["hash"] = digest
        data.setdefault("sessions", {})
        _write(data)
    clear_setup_token()
    return True


def get_username():
    with _FILE_LOCK:
        return _read().get("username", "")


def verify_password(username, password):
    with _FILE_LOCK:
        data = _read()
    expected_user = data.get("username", "")
    # 兼容旧数据（无 username）：任何用户名都接受，只要密码对
    if expected_user and not hmac.compare_digest(str(username or ""), expected_user):
        return False
    if not data.get("salt") or not data.get("hash"):
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", str(password or "").encode("utf-8"), bytes.fromhex(data["salt"]), PBKDF2_ROUNDS
    ).hex()
    return hmac.compare_digest(digest, data["hash"])


import threading

_FILE_LOCK = threading.RLock()  # 串行化所有 .auth.json 读写，避免并发写冲突


def _read():
    if not AUTH_FILE.exists():
        return {}
    try:
        return json.loads(AUTH_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(data):
    """原子写：唯一临时文件名 + 进程内锁，避免并发覆盖"""
    with _FILE_LOCK:
        tmp = AUTH_FILE.with_name(f".auth.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.replace(tmp, AUTH_FILE)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
        try:
            os.chmod(AUTH_FILE, 0o600)
        except OSError:
            pass


def create_session():
    """创建新会话 token，返回 (token, expires_at)"""
    token = _random_hex(32)
    expires = time.time() + SESSION_SECONDS
    with _FILE_LOCK:
        data = _read()
        sessions = data.get("sessions", {})
        now = time.time()
        data["sessions"] = {k: v for k, v in sessions.items() if v > now}
        data["sessions"][token] = expires
        _write(data)
    return token, expires


def valid_session(token):
    """校验会话。只读检查，不写盘（避免每个请求都写文件引发并发冲突）。"""
    if not token:
        return False
    with _FILE_LOCK:
        data = _read()
    expires = (data.get("sessions") or {}).get(token)
    if not expires or expires < time.time():
        return False
    return True


def destroy_session(token):
    with _FILE_LOCK:
        data = _read()
        (data.get("sessions") or {}).pop(token, None)
        _write(data)
    return True


def list_sessions():
    with _FILE_LOCK:
        data = _read()
    now = time.time()
    return sum(1 for v in (data.get("sessions") or {}).values() if v > now)


class _lock_file:
    """保留兼容：内部改为一次性读写，__exit__ 不再无条件写盘"""

    def __enter__(self):
        _FILE_LOCK.acquire()
        self.data = _read()
        self._changed = False
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is None and self._changed:
                _write(self.data)
        finally:
            _FILE_LOCK.release()
        return False


def cookie_header(token, max_age=SESSION_SECONDS):
    return (
        f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; "
        f"Max-Age={max_age}"
    )


def clear_cookie_header():
    return f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
