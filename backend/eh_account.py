"""EH 账号信息：图片额度、GP/Credits/Hath 余额

数据来自带 Cookie 抓 HTML（官方 API 没有账户端点）：
    home.php            Image Limits（图片额度）
    exchange.php?t=gp   Available kGP
    exchange.php?t=hath Available Credits/Hath
"""

import re
import time
import urllib.request
from pathlib import Path

import eh_client
import probe


def _strip_tags(s):
    return re.sub(r"<[^>]+>", "", s).replace(",", "").strip()


def _fetch(url, cookie_str, host="https://e-hentai.org"):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": probe.UA, "Cookie": cookie_str, "Referer": host},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_image_limits(html):
    """解析 home.php 的 Image Limits 区块，兼容新旧文案与 IP 制"""
    result = {"mode": "unknown", "used": None, "limit": None, "reset_cost_gp": None, "note": ""}
    low = html.lower()

    # IP 制：不显示数值（多种文案）
    ip_markers = (
        "you are currently using ip-based limits",
        "your ip is currently restricted",
        "unlock a high-resolution quota",
        "revert you to ip-based limits",
    )
    if any(m in low for m in ip_markers):
        result["mode"] = "ip"
        if "no restrictions are currently in effect" in low:
            result["note"] = "IP 制额度，当前未受限"
        elif "your ip is currently restricted" in low or "high request rate" in low:
            result["note"] = "⚠ IP 制额度：当前 IP 已被限制到低分辨率图片（通常是短时间请求过多，稍等或换出口 IP 恢复）"
        else:
            result["note"] = "IP 制额度，不显示数值。铜星或 More Pages Hathperk 可转账户制"
        result["unlock_cost_gp"] = 20000 if "20,000" in html or "20000" in html else None
        return result

    # 账户制：You are currently at X towards your account limit of Y.
    m = re.search(
        r"You are currently at\s*(.+?)\s+towards your account limit of\s*(.+?)\s*\.",
        html, re.I | re.S,
    )
    if not m:
        # 旧文案
        m = re.search(r"You are currently at\s*(.+?)\s+towards a limit of\s*(.+?)\s*\.", html, re.I | re.S)
    if m:
        try:
            result["used"] = int(_strip_tags(m.group(1)))
            result["limit"] = int(_strip_tags(m.group(2)))
            result["mode"] = "account"
        except ValueError:
            pass

    # 重置花费
    c = re.search(r"reset your image quota by spending\s*(.+?)\s*GP", html, re.I | re.S)
    if not c:
        c = re.search(r"Reset Cost:\s*(.+?)\s*GP", html, re.I | re.S)
    if c:
        try:
            result["reset_cost_gp"] = int(_strip_tags(c.group(1)))
        except ValueError:
            pass
    return result


def parse_balance(html, kind):
    """解析 exchange.php 的 Available 数值；gp 单位为 kGP"""
    m = re.search(rf"Available:\s*([0-9,]*)\s*{kind}", html, re.I)
    if not m:
        return None
    try:
        val = int(m.group(1).replace(",", ""))
        return val * 1000 if kind == "kGP" else val
    except ValueError:
        return None


_ACCOUNT_CACHE = {}  # {site_key: (timestamp, result)}，避免反复访问 EH 站点
_ACCOUNT_TTL = 300   # 5 分钟


def invalidate_cache(site_key=None):
    """强制刷新：换 Cookie 后调用，下次查询重新访问 EH"""
    if site_key:
        _ACCOUNT_CACHE.pop(site_key, None)
    else:
        _ACCOUNT_CACHE.clear()


def get_account_info(cfg, site_key="e"):
    """返回账号额度与余额信息（5分钟缓存，避免高频访问 EH）"""
    cached = _ACCOUNT_CACHE.get(site_key)
    if cached and time.time() - cached[0] < _ACCOUNT_TTL:
        return cached[1]
    result = _fetch_account_info(cfg, site_key)
    _ACCOUNT_CACHE[site_key] = (time.time(), result)
    return result


def _fetch_account_info(cfg, site_key="e"):
    """真正抓取 EH 账号页（内部函数）"""
    raw = cfg.get("sites") or {}
    site_cfg = raw.get(site_key) or {}
    cookies = site_cfg.get("cookies") or cfg.get("cookies") or {}
    cookie_str = eh_client.cookie_header(cookies)
    host = eh_client.SITE_PRESETS[site_key]["host"]
    eh_client.install_proxy(cfg.get("proxy", ""))

    from urllib.error import HTTPError
    result = {"site": site_key, "checked_at": time.time(), "limits": {}, "balance": {}, "errors": []}

    try:
        html = _fetch(host + "/home.php", cookie_str, host)
        result["limits"] = parse_image_limits(html)
    except HTTPError as exc:
        result["errors"].append(f"home.php HTTP {exc.code}")
        result["limits"] = parse_image_limits("")  # 默认值
    except Exception as exc:
        result["errors"].append(f"home.php: {exc}")
        result["limits"] = parse_image_limits("")

    for kind, key in (("kGP", "gp"), ("Credits", "credits"), ("Hath", "hath")):
        page = "gp" if kind == "kGP" else "hath"
        try:
            html = _fetch(f"{host}/exchange.php?t={page}", cookie_str, host)
            result["balance"][key] = parse_balance(html, kind)
        except Exception as exc:
            result["balance"][key] = None
            result["errors"].append(f"{key}: {str(exc)[:60]}")
        time.sleep(0.3)

    return result
