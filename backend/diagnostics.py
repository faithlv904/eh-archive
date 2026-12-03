"""诊断模块：逐环节检测系统状态，输出可读的原因与建议

每一项返回统一结构：
    {"name": 环节名, "status": "ok|warn|error|skip", "detail": 具体状态, "hint": 修复建议}
"""

import json
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path

import eh_client
import onedrive
import store


def _item(name, status, detail, hint=""):
    return {"name": name, "status": status, "detail": str(detail), "hint": hint}


def check_runtime():
    """运行环境：Python、依赖、目录权限"""
    import sys
    items = []
    items.append(_item("Python 版本", "ok" if sys.version_info >= (3, 8) else "error",
                       f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
                       "需要 Python 3.8+" if sys.version_info < (3, 8) else ""))
    root = Path(__file__).resolve().parent.parent
    data = root / "data"
    items.append(_item("数据目录", "ok" if data.is_dir() else "error", str(data),
                       "目录不存在" if not data.is_dir() else ""))
    cfg = data / "config.json"
    legacy = root / "cookies.json"
    ok = cfg.exists() or legacy.exists()
    items.append(_item("配置文件", "ok" if ok else "warn",
                       str(cfg) if cfg.exists() else ("旧版 cookies.json" if legacy.exists() else "将由应用自动创建"),
                       "" if ok else "首次启动会自动生成"))
    return items


def check_auth():
    import auth
    items = []
    if not auth.is_configured():
        items.append(_item("登录密码", "warn", "未初始化", "首次访问页面时设置密码"))
    else:
        items.append(_item("登录密码", "ok", f"已设置，活跃会话 {auth.list_sessions()} 个"))
    return items


def check_config():
    root = Path(__file__).resolve().parent.parent
    cfg_path = root / "data" / "config.json"
    if not cfg_path.exists():
        legacy = root / "cookies.json"
        if not legacy.exists():
            return [_item("配置读取", "warn", "配置文件将由应用自动创建", "首次启动后刷新诊断")]
        cfg_path = legacy
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [_item("配置读取", "error", str(exc), "JSON 格式错误，检查引号/逗号")]
    items = [_item("配置读取", "ok", "JSON 有效")]
    proxy = cfg.get("proxy", "")
    if proxy:
        host = proxy.split("://")[-1].split(":")[0]
        port = int(proxy.rsplit(":", 1)[-1].split("/")[0]) if ":" in proxy else 7897
        sock = socket.socket()
        sock.settimeout(2)
        try:
            result = sock.connect_ex((host, port))
            items.append(_item("代理端口", "ok" if result == 0 else "error",
                               f"{host}:{port} {'可连接' if result == 0 else '无法连接'}",
                               "" if result == 0 else "确认 Clash Verge 已启动、端口正确"))
        except Exception as exc:
            items.append(_item("代理端口", "error", str(exc), "检查代理软件"))
        finally:
            sock.close()
    else:
        items.append(_item("网络模式", "ok", "直连（服务器模式）"))
    return items


def check_eh(cfg):
    """检测 EH 双站 Cookie 与连通性（只测收藏页首字节，不抓全量）"""
    items = []
    sites = []
    raw = cfg.get("sites") or {}
    for key, overrides in raw.items():
        if key not in eh_client.SITE_PRESETS or not isinstance(overrides, dict):
            continue
        if overrides.get("enabled") is False:
            continue
        preset = eh_client.SITE_PRESETS[key]
        cookies = overrides.get("cookies") or cfg.get("cookies") or {}
        missing = [k for k in preset["required"] if not cookies.get(k)]
        if missing:
            items.append(_item(f"EH {preset['label']} Cookie", "error",
                               f"缺少 {', '.join(missing)}", "在设置页填入对应 Cookie"))
            continue
        items.append(_item(f"EH {preset['label']} Cookie", "ok", "字段齐全"))
        sites.append((key, preset, cookies))

    if not sites:
        return items

    proxy = cfg.get("proxy", "")
    eh_client.install_proxy(proxy)
    for key, preset, cookies in sites:
        cookie_str = eh_client.cookie_header(cookies)
        try:
            final_url, html = eh_client.probe.http_get(
                preset["favorites"] + "?inline_set=dm_e", cookie_str, preset["host"], timeout=20,
            )
            ok, diag = eh_client.probe.check_login(html, key)
            if ok:
                count = len(eh_client.probe.parse_favorites(html))
                items.append(_item(f"EH {preset['label']} 连通", "ok", f"登录正常，本页 {count} 个画廊"))
            else:
                # 区分 IP 限流 vs Cookie 失效，给对应建议（不再混为一谈）
                dl = diag.lower()
                ip_block = any(k in dl for k in ("banned", "quota", "限流", "封禁", "sad panda"))
                cookie_bad = any(k in dl for k in ("未登录", "登录失效", "cookie", "login"))
                status = "error" if ip_block else "warn"
                if ip_block:
                    fix = "IP 被限流/封禁：暂停 EH 请求等几小时，或换出口 IP（设置→代理）"
                elif cookie_bad:
                    fix = "Cookie 失效：去设置页重新填写该站 Cookie"
                else:
                    fix = "检查 Cookie 与网络；可点额度详情看具体错误"
                items.append(_item(f"EH {preset['label']} 连通", status, diag, fix))
        except Exception as exc:
            items.append(_item(f"EH {preset['label']} 连通", "error", str(exc)[:150],
                               "检查网络/代理/Cookie"))
    return items


def check_data():
    root = Path(__file__).resolve().parent.parent / "data"
    stats = store.stats(root)
    items = [_item("本地数据", "ok" if stats["total"] > 0 else "warn",
                   f"{stats['total']} 个画廊，{stats['with_cover']} 张封面，{stats['with_local_archive']} 个本地 zip")]
    if stats["total"] == 0:
        items.append(_item("数据提示", "warn", "还没有画廊", "点「同步收藏」开始"))
    return items


def check_onedrive():
    items = []
    st = onedrive.status()
    if st.get("connected"):
        items.append(_item("OneDrive 授权", "ok", f"{st.get('account')}，已连接"))
    else:
        items.append(_item("OneDrive 授权", "warn", st.get("message", "未连接"),
                           "点「连接 OneDrive」用微软账号登录授权"))
    return items


def run_all(cfg):
    result = []
    result.append({"section": "运行环境", "items": check_runtime()})
    result.append({"section": "登录", "items": check_auth()})
    result.append({"section": "配置与网络", "items": check_config()})
    result.append({"section": "EH 站点", "items": check_eh(cfg)})
    result.append({"section": "本地数据", "items": check_data()})
    result.append({"section": "OneDrive", "items": check_onedrive()})
    return {
        "checked_at": time.time(),
        "sections": result,
        "summary": {
            "ok": sum(1 for s in result for i in s["items"] if i["status"] == "ok"),
            "warn": sum(1 for s in result for i in s["items"] if i["status"] == "warn"),
            "error": sum(1 for s in result for i in s["items"] if i["status"] == "error"),
        },
    }
