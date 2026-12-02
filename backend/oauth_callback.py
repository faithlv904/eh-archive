"""临时 OAuth 回调服务器

rclone 公共 client_id 注册的回调地址是 http://localhost:53682/，
所以授权时必须有一个服务监听本机 53682 接住 code。
本模块在主应用进程内启动一个轻量 HTTPServer，仅处理 OAuth 回调。
"""

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import onedrive

CALLBACK_PORT = 53682
CALLBACK_PATH = "/"

_state = {"server": None, "thread": None, "result": None, "octx": None}
_lock = threading.Lock()


def set_context(octx):
    """授权发起时存入本次 OAuth 上下文（state/client/redirect_uri/provider）"""
    with _lock:
        _state["octx"] = octx
        _state["result"] = None


def get_result():
    with _lock:
        return _state["result"]


class CallbackHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # 静默，避免把 code 写进日志

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        code = query.get("code", [""])[0]
        state = query.get("state", [""])[0]
        error = query.get("error_description", [""])[0]

        with _lock:
            octx = _state["octx"]

        ok, message = False, ""
        if error:
            message = error
        elif not code:
            message = "未收到授权码"
        elif not octx or state != octx.get("state"):
            message = "state 校验失败"
        else:
            try:
                tokens = onedrive.exchange_code(
                    code, octx["client_id"], octx["client_secret"],
                    octx["redirect_uri"], octx["provider"],
                )
                if "access_token" not in tokens:
                    raise RuntimeError(tokens.get("error_description", tokens.get("error", "未知错误")))
                onedrive.save_tokens(
                    tokens, octx["client_id"], octx["client_secret"], octx["provider"]
                )
                ok = True
                message = "授权成功"
            except Exception as exc:
                message = str(exc)[:200]

        with _lock:
            _state["result"] = {"ok": ok, "message": message}

        html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>OneDrive 授权</title></head>
<body style="font-family:sans-serif;text-align:center;padding:60px;background:#0c0e13;color:#eef0f5">
<h1 style="color:{'#5ddba0' if ok else '#f0738b'}">
{'✓ 授权成功' if ok else '✗ 授权失败'}</h1>
<p>{message}</p>
<p style="color:#7d8598;font-size:13px">可以关闭此窗口，回到归档页面。</p>
</body></html>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html.encode("utf-8"))))
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

        # 授权完成后关闭服务器
        threading.Timer(1.0, stop).start()


def start(octx):
    """启动回调服务器（若已在运行则复用）"""
    set_context(octx)
    with _lock:
        if _state["server"] is not None:
            return True, "回调服务器已在运行"
    try:
        server = HTTPServer(("127.0.0.1", CALLBACK_PORT), CallbackHandler)
    except OSError as exc:
        return False, f"无法监听 {CALLBACK_PORT} 端口: {exc}（检查是否被占用）"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with _lock:
        _state["server"] = server
        _state["thread"] = thread
    return True, "回调服务器已启动"


def stop():
    with _lock:
        server = _state["server"]
        _state["server"] = None
    if server:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
