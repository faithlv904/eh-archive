"""OneDrive OAuth + Graph 上传模块

支持两种云：
    global（默认）：全球版，支持个人 Microsoft 账号（含 Microsoft 365 家庭版）
    cn：世纪互联（21Vianet），只支持组织账号

全球版个人账号可用 rclone 内置公共凭据，无需自己注册 Azure 应用——
授权体验就是"跳转到微软登录，登录完自动回来"。

端点：
    global 授权 https://login.microsoftonline.com/common/oauth2/v2.0/{authorize,token}
           Graph  https://graph.microsoft.com/v1.0
    cn     授权 https://login.chinacloudapi.cn/common/oauth2/v2.0/{authorize,token}
           Graph  https://microsoftgraph.chinacloudapi.cn/v1.0
"""

import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# rclone 内置公共凭据（个人账号授权用，无需注册 Azure 应用）
RCLONE_CLIENT_ID = "b15665d9-eda6-4092-8539-0eec376afd59"
RCLONE_OBSCURED_SECRET = "_JUdzh3LnKNqSPcf4Wu5fgMFIQOI8glZu_akYgR8yf6egowNBg-R"
_CRYPT_KEY = bytes([
    0x9c, 0x93, 0x5b, 0x48, 0x73, 0x0a, 0x55, 0x4d,
    0x6b, 0xfd, 0x7c, 0x63, 0xc8, 0x86, 0xa9, 0x2b,
    0xd3, 0x90, 0x19, 0x8e, 0xb8, 0x12, 0x8a, 0xfb,
    0xf4, 0xde, 0x16, 0x2b, 0x8b, 0x95, 0xf6, 0x38,
])

PROVIDERS = {
    "global": {
        "auth_host": "https://login.microsoftonline.com",
        "graph": "https://graph.microsoft.com/v1.0",
    },
    "cn": {
        "auth_host": "https://login.chinacloudapi.cn",
        "graph": "https://microsoftgraph.chinacloudapi.cn/v1.0",
    },
}
TENANT = "common"
SCOPE = "offline_access Files.ReadWrite.All User.Read"
TOKEN_FILE = Path(__file__).resolve().parent.parent / "data" / ".onedrive_token.json"

CHUNK_SIZE = 320 * 1024 * 10  # 3.2 MiB（320 KiB 整数倍）
SIMPLE_UPLOAD_LIMIT = 10 * 1024 * 1024


_CACHED_SECRET = None


def _default_secret():
    """还原 rclone 混淆过的公共 client_secret（AES-CTR + 固定 key），结果缓存"""
    global _CACHED_SECRET
    if _CACHED_SECRET is not None:
        return _CACHED_SECRET
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        raw = base64.urlsafe_b64decode(RCLONE_OBSCURED_SECRET + "=" * (-len(RCLONE_OBSCURED_SECRET) % 4))
        iv, ct = raw[:16], raw[16:]
        dec = Cipher(algorithms.AES(_CRYPT_KEY), modes.CTR(iv)).decryptor()
        _CACHED_SECRET = (dec.update(ct) + dec.finalize()).decode()
        return _CACHED_SECRET
    except ImportError:
        # 退化为调用 openssl（服务器通常自带）
        import subprocess, tempfile
        raw = base64.urlsafe_b64decode(RCLONE_OBSCURED_SECRET + "=" * (-len(RCLONE_OBSCURED_SECRET) % 4))
        iv, ct = raw[:16], raw[16:]
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(ct)
            path = f.name
        try:
            out = subprocess.run(
                ["openssl", "enc", "-d", "-aes-256-ctr", "-K", _CRYPT_KEY.hex(), "-iv", iv.hex(), "-in", path],
                capture_output=True, timeout=10,
            )
            _CACHED_SECRET = out.stdout.decode().strip()
            return _CACHED_SECRET
        finally:
            os.unlink(path)


def get_config(cfg=None):
    """返回 (provider, client_id, client_secret, folder)，缺省用 rclone 公共凭据"""
    if cfg is None:
        cfg = {}
    od = cfg.get("onedrive") or {}
    provider = od.get("provider", "global").lower()
    if provider not in PROVIDERS:
        provider = "global"
    client_id = od.get("client_id") or RCLONE_CLIENT_ID
    client_secret = od.get("client_secret") or _default_secret()
    return provider, client_id, client_secret, od.get("folder", "EH Archive")


def _endpoints(provider):
    p = PROVIDERS[provider]
    return p["auth_host"], p["graph"]


def auth_url(client_id, redirect_uri, state, provider="global"):
    auth_host, _ = _endpoints(provider)
    params = urllib.parse.urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": SCOPE,
        "state": state,
    })
    return f"{auth_host}/{TENANT}/oauth2/v2.0/authorize?{params}"


def _post_form(url, fields, timeout=30):
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        # 带上响应体，便于诊断 401/400 的真实原因（微软会返回具体 AADSTS 错误码）
        detail = exc.read().decode("utf-8", errors="replace")[:600]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc


def _token_url(provider):
    auth_host, _ = _endpoints(provider)
    return f"{auth_host}/{TENANT}/oauth2/v2.0/token"


def exchange_code(code, client_id, client_secret, redirect_uri, provider="global"):
    return _post_form(_token_url(provider), {
        "client_id": client_id,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_secret": client_secret,
        "scope": SCOPE,
    })


def refresh_token(refresh_tok, client_id, client_secret, provider="global"):
    result = _post_form(_token_url(provider), {
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": refresh_tok,
        "client_secret": client_secret,
        "scope": SCOPE,
    })
    if "access_token" in result and "refresh_token" not in result:
        result["refresh_token"] = refresh_tok
    return result


def save_tokens(tokens, client_id, client_secret, provider="global"):
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "access_token": tokens.get("access_token", ""),
        "refresh_token": tokens.get("refresh_token", ""),
        "expires_at": time.time() + int(tokens.get("expires_in", 3600)) - 60,
        "client_id": client_id,
        "client_secret": client_secret,
        "provider": provider,
        "obtained_at": time.time(),
    }
    tmp = TOKEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, TOKEN_FILE)
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass


def load_tokens():
    if not TOKEN_FILE.exists():
        return None
    try:
        return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def get_access_token():
    """取有效 access_token，过期则刷新；返回 (token, error)"""
    data = load_tokens()
    if not data:
        return None, "尚未授权 OneDrive"
    if data.get("expires_at", 0) > time.time() and data.get("access_token"):
        return data["access_token"], None
    if not data.get("refresh_token"):
        return None, "refresh token 缺失，请重新授权"
    try:
        tokens = refresh_token(
            data["refresh_token"], data["client_id"],
            data["client_secret"], data.get("provider", "global"),
        )
    except Exception as exc:
        return None, f"刷新令牌失败: {exc}"
    if "access_token" not in tokens:
        return None, f"刷新令牌失败: {tokens.get('error_description', tokens.get('error', '未知'))}"
    save_tokens(tokens, data["client_id"], data["client_secret"], data.get("provider", "global"))
    return tokens["access_token"], None


def status():
    data = load_tokens()
    if not data:
        return {"connected": False, "message": "尚未授权 OneDrive"}
    provider = data.get("provider", "global")
    return {
        "connected": True,
        "provider": provider,
        "account": "个人 Microsoft 账号" if provider == "global" else "世纪互联组织账号",
        "expires_at": data.get("expires_at"),
        "obtained_at": data.get("obtained_at"),
    }


def unlink():
    """断开授权（删除本地 token）"""
    try:
        TOKEN_FILE.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _graph_request(method, url, token, headers=None, data=None, timeout=60):
    h = {"Authorization": f"Bearer {token}"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def _graph_base():
    data = load_tokens() or {}
    return _endpoints(data.get("provider", "global"))[1]


def ensure_folder(folder, token):
    graph = _graph_base()
    parts = [p for p in folder.strip("/").split("/") if p]
    current = ""
    for part in parts:
        parent = f"/me/drive/root:{current}:" if current else "/me/drive/root"
        body = json.dumps({
            "name": part,
            "folder": {},
            "@microsoft.graph.conflictBehavior": "fail",
        }).encode("utf-8")
        try:
            _graph_request("POST", graph + parent + "/children", token,
                           {"Content-Type": "application/json"}, body)
        except urllib.error.HTTPError as exc:
            if exc.code != 409:
                raise
        current += "/" + part
    return "/me/drive/root:" + current if current else "/me/drive/root"


def upload_small(local_path, remote_path, token, timeout=120):
    graph = _graph_base()
    data = Path(local_path).read_bytes()
    url = f"{graph}/me/drive/root:/{urllib.parse.quote(remote_path)}:/content"
    try:
        _, body = _graph_request("PUT", url, token,
                                 {"Content-Type": "application/octet-stream"}, data, timeout)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"简单上传失败 HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:200]}") from exc
    return json.loads(body.decode("utf-8", errors="replace"))


def upload_large(local_path, remote_path, token, progress=None, io_guard=None):
    graph = _graph_base()
    session_url = f"{graph}/me/drive/root:/{urllib.parse.quote(remote_path)}:/createUploadSession"
    body = json.dumps({
        "item": {
            "@microsoft.graph.conflictBehavior": "replace",
            "name": Path(remote_path).name,
        }
    }).encode("utf-8")
    try:
        _, resp = _graph_request("POST", session_url, token,
                                 {"Content-Type": "application/json"}, body)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"创建上传会话失败 HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:200]}") from exc

    session = json.loads(resp.decode("utf-8", errors="replace"))
    upload_url = session["uploadUrl"]
    total = Path(local_path).stat().st_size

    with open(local_path, "rb") as f:
        offset = 0
        while offset < total:
            # IO 背压：读下一片前检查系统压力，与下载共用同一实例
            if io_guard:
                io_guard.wait_if_needed()
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            end = offset + len(chunk)
            req = urllib.request.Request(
                upload_url, data=chunk,
                headers={
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end - 1}/{total}",
                },
                method="PUT",
            )
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    resp_body = r.read()
                    if r.status == 201:
                        return json.loads(resp_body.decode("utf-8", errors="replace"))
            except urllib.error.HTTPError as exc:
                raise RuntimeError(f"分片上传失败 HTTP {exc.code} @ {offset}") from exc
            offset = end
            if progress:
                progress(offset, total)
    return {"name": Path(remote_path).name, "size": total}


def upload_file(local_path, remote_folder, filename, progress=None, io_guard=None):
    token, err = get_access_token()
    if err:
        raise RuntimeError(err)
    ensure_folder(remote_folder, token)
    remote_path = f"{remote_folder}/{filename}".strip("/")
    size = Path(local_path).stat().st_size
    if size <= SIMPLE_UPLOAD_LIMIT:
        return upload_small(local_path, remote_path, token)
    return upload_large(local_path, remote_path, token, progress, io_guard=io_guard)


def safe_filename(name):
    """清理 OneDrive 文件名中的非法字符（Graph API 会拒绝 | : * ? < > \" 等）。
    同时去掉控制字符、压缩连续空格、限制长度。
    """
    import re as _re
    s = str(name)
    # OneDrive/Windows 非法字符
    s = _re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", s)
    s = _re.sub(r"\s+", " ", s).strip(" ._")
    return s[:180] or "gallery"


def delete_remote(remote_path):
    token, err = get_access_token()
    if err:
        raise RuntimeError(err)
    try:
        _graph_request("DELETE", f"{_graph_base()}/me/drive/root:/{urllib.parse.quote(remote_path)}", token)
        return True
    except urllib.error.HTTPError:
        return False


def list_files(path=""):
    """列出 OneDrive 指定路径下的文件（含 name/size/webUrl），用于反向核对"""
    token, err = get_access_token()
    if err:
        raise RuntimeError(err)
    graph = _graph_base()
    rel = urllib.parse.quote(path.strip("/"))
    url = f"{graph}/me/drive/root:/{rel}:/children" if rel else f"{graph}/me/drive/root/children"
    files = []
    pages = 0
    while url:
        _, body = _graph_request("GET", url, token, timeout=60)
        data = json.loads(body.decode("utf-8", errors="replace"))
        files.extend(
            {"name": it["name"], "size": it.get("size", 0),
             "webUrl": it.get("webUrl", ""), "path": (path.strip("/") + "/" + it["name"]).strip("/")}
            for it in data.get("value", []) if "file" in it
        )
        pages += 1
        url = data.get("@odata.nextLink", "")  # Graph 分页：默认每页约200个
        if pages > 100:  # 安全上限（20000 个文件）
            break
    return {"path": path, "files": files}


def list_folders(path=""):
    """列出 OneDrive 指定路径下的文件夹，供设置页选择"""
    token, err = get_access_token()
    if err:
        raise RuntimeError(err)
    graph = _graph_base()
    rel = urllib.parse.quote(path.strip("/"))
    url = f"{graph}/me/drive/root:/{rel}:/children" if rel else f"{graph}/me/drive/root/children"
    try:
        _, body = _graph_request("GET", url, token, timeout=30)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {"path": path, "folders": [], "error": "路径不存在"}
        raise
    data = json.loads(body.decode("utf-8", errors="replace"))
    folders = [
        {"name": it["name"], "path": (path.strip("/") + "/" + it["name"]).strip("/")}
        for it in data.get("value", []) if "folder" in it
    ]
    folders.sort(key=lambda x: x["name"].lower())
    return {"path": path, "folders": folders}


def file_info(remote_path):
    """查询远端文件信息：存在返回 {name,size,webUrl,...}，不存在返回 None"""
    token, err = get_access_token()
    if err:
        raise RuntimeError(err)
    graph = _graph_base()
    rel = urllib.parse.quote(remote_path.strip("/"))
    url = f"{graph}/me/drive/root:/{rel}?$select=name,size,webUrl,lastModifiedDateTime"
    try:
        _, body = _graph_request("GET", url, token, timeout=30)
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 400):
            return None
        raise
    return json.loads(body.decode("utf-8", errors="replace"))


def file_web_url(remote_path):
    """取文件的 webUrl（浏览器直接打开），不存在返回空串"""
    info = file_info(remote_path)
    return (info or {}).get("webUrl", "")


def download_file(remote_path, dest, progress=None, timeout=180):
    """从 OneDrive 下载文件到本地。Graph /content 会 302 到预认证 URL。"""
    token, err = get_access_token()
    if err:
        raise RuntimeError(err)
    graph = _graph_base()
    url = f"{graph}/me/drive/root:/{urllib.parse.quote(remote_path.strip('/'))}:/content"
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")

    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    # 不跟随重定向，手动处理以拿到预认证 URL（避免 Authorization 头泄漏到第三方）
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        try:
            resp = opener.open(req, timeout=timeout)
            redirect_url = resp.headers.get("Location")
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                redirect_url = exc.headers.get("Location")
            else:
                raise RuntimeError(f"下载失败 HTTP {exc.code}") from exc
        if not redirect_url:
            raise RuntimeError("下载响应没有重定向地址")

        with urllib.request.urlopen(redirect_url, timeout=timeout) as r:
            total = int(r.headers.get("Content-Length", 0))
            done = 0
            with open(tmp, "wb") as f:
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress and total:
                        progress(done, total)
        tmp.replace(dest)
        return dest
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
