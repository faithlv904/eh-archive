#!/usr/bin/env python3
"""EH 公共工具模块（零第三方依赖，Python 3.8+）

本模块最初是可行性验证脚本，现为后端运行时依赖：
backend/eh_client.py 与 backend/eh_account.py 依赖这里的 UA、http_get、
check_login、parse_favorites 等函数。请勿删除。

同时支持表站（E-Hentai）与里站（ExHentai），验证三件事：
1. 你的 Cookie 能否通过 favorites.php 的登录校验（#favform 锚点）
2. 能否解析出收藏画廊列表（gid / token / 分类 / 收藏时间）
3. 能否拿到封面（gdata API 的 thumb 字段）—— 网页封面墙的数据源

两站端点不同（来自 EhViewer 官方配置）：
    表站 收藏页 https://e-hentai.org/favorites.php   API https://api.e-hentai.org/api.php
    里站 收藏页 https://exhentai.org/favorites.php   API https://s.exhentai.org/api.php
里站额外需要 igneous Cookie；表站不需要。

用法：
    python probe.py                      # 读取同目录 cookies.json
    python probe.py path/to/cookies.json # 指定配置文件

配置格式见 cookies.example.json。只读取，不上传任何 Cookie。
"""

import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 站点预设：收藏页 / API / 来源头 / 必需 Cookie
SITE_PRESETS = {
    "e": {
        "label": "表站 E-Hentai",
        "host": "https://e-hentai.org",
        "favorites": "https://e-hentai.org/favorites.php",
        "api": "https://api.e-hentai.org/api.php",
        "required": ("ipb_member_id", "ipb_pass_hash"),
    },
    "ex": {
        "label": "里站 ExHentai",
        "host": "https://exhentai.org",
        "favorites": "https://exhentai.org/favorites.php",
        "api": "https://s.exhentai.org/api.php",
        "required": ("ipb_member_id", "ipb_pass_hash", "igneous"),
    },
}
ALL_COOKIE_KEYS = ("ipb_member_id", "ipb_pass_hash", "igneous", "star")


def install_proxy(proxy_url):
    """显式安装代理 opener，绕开系统代理/VSCode 环境的检测差异。

    proxy_url 形如 http://127.0.0.1:7897（Clash Verge Rev 混合端口）。
    传 None 或空串则不代理（海外服务器直接跑时用）。
    """
    if not proxy_url:
        urllib.request.install_opener(urllib.request.build_opener())
        return "直连（未启用代理）"
    handler = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    opener = urllib.request.build_opener(handler)
    urllib.request.install_opener(opener)
    return f"代理 {proxy_url}"


def load_config(path):
    """解析配置，兼容旧版单站点格式，返回站点列表与全局选项"""
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    # 代理优先级：配置文件 > 环境变量 HTTP_PROXY/HTTPS_PROXY > 无
    proxy = cfg.get("proxy")
    if proxy is None:
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    global_opts = {
        "max_pages": int(cfg.get("max_pages", 2)),
        "delay": float(cfg.get("delay", 1.5)),
        "dump_html": bool(cfg.get("dump_html", False)),
        "sample_size": int(cfg.get("sample_size", 5)),
        "proxy": proxy,
    }

    raw_sites = cfg.get("sites")
    if not raw_sites:
        # 向后兼容旧格式：单个 cookies 对象视为表站
        raw_sites = {"e": {"cookies": cfg.get("cookies", {})}}

    sites = []
    for key, overrides in raw_sites.items():
        key = key.lower()
        if key not in SITE_PRESETS:
            print(f"[警告] 未知站点 '{key}'，已跳过。可选: {', '.join(SITE_PRESETS)}")
            continue
        if overrides is False or (isinstance(overrides, dict) and overrides.get("enabled") is False):
            continue
        preset = SITE_PRESETS[key]
        if not isinstance(overrides, dict):
            overrides = {}
        cookies = overrides.get("cookies") or cfg.get("cookies") or {}
        missing = [k for k in preset["required"] if not cookies.get(k)]
        if missing:
            print(f"[警告] {preset['label']} 缺少 Cookie: {', '.join(missing)}，跳过该站")
            continue
        sites.append({
            "key": key,
            "label": preset["label"],
            "host": overrides.get("host", preset["host"]),
            "favorites": overrides.get("favorites", preset["favorites"]),
            "api": overrides.get("api", preset["api"]),
            "cookies": cookies,
        })

    if not sites:
        raise SystemExit("[配置错误] 没有可用的站点配置，请检查 cookies.json")
    return sites, global_opts


def cookie_header(cookies):
    return "; ".join(f"{k}={cookies[k]}" for k in ALL_COOKIE_KEYS if cookies.get(k))


def http_get(url, cookie_str, referer, timeout=30):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Cookie": cookie_str,
            "Referer": referer,
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.geturl(), resp.read().decode("utf-8", errors="replace")


def http_get_with_status(url, cookie_str, referer, timeout=30):
    """同 http_get，但额外返回 (状态码, 响应头)，用于精确诊断 IP 限流/Cookie 失效。
    返回 (final_url, html, status_code, headers)；HTTP 4xx 时 html 为错误页内容。"""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Cookie": cookie_str,
            "Referer": referer,
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (resp.geturl(), resp.read().decode("utf-8", errors="replace"),
                    resp.status, dict(resp.headers.items()))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return (url, body, exc.code, dict(exc.headers.items()) if exc.headers else {})


def http_post_json(url, payload, cookie_str, referer, timeout=30):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "User-Agent": UA,
            "Cookie": cookie_str,
            "Referer": referer,
            "Origin": referer.rstrip("/"),
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def http_post_form(url, params, cookie_str, referer, timeout=30):
    """POST application/x-www-form-urlencoded 表单（EH 收藏操作用），返回响应文本。"""
    data = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "User-Agent": UA,
            "Cookie": cookie_str,
            "Referer": referer,
            "Origin": referer.rstrip("/"),
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def unfavorite(site, gid, token, cookie_str):
    """从 EH 收藏夹移除画廊（真正的取消收藏，不只是删本地）。
    用 gallerypopups.php 的 favdel 操作（PicaComic 同款，已验证）。
    返回 (成功?, 说明)。"""
    host = site["host"]
    url = f"{host}/gallerypopups.php?gid={gid}&t={token}&act=addfav"
    params = {
        "favcat": "favdel",
        "favnote": "",
        "apply": "Apply Changes",
        "update": "1",
    }
    try:
        html = http_post_form(url, params, cookie_str, host + f"/g/{gid}/{token}/")
        # EH 成功时返回 HTML（以 < 开头），失败/限流时返回空或错误文本
        if html and html.lstrip().startswith("<") and "sad panda" not in html.lower():
            return True, "已从 EH 收藏夹移除"
        kind, detail = classify_access(html, 200, site.get("key", "e"), False, {})
        return False, f"EH 未确认移除：{detail}"
    except urllib.error.HTTPError as exc:
        return False, f"EH 返回 HTTP {exc.code}"
    except Exception as exc:
        return False, f"请求失败：{str(exc)[:100]}"


GALLERY_RE = re.compile(r"/g/(\d+)/([0-9a-f]+)/", re.I)
# HTML 属性顺序不固定，id 在前/在后两种写法都覆盖
POSTED_RES_TMPL = (
    r'<div[^>]*id="posted_{gid}"[^>]*title="([^"]*)"',
    r'<div[^>]*title="([^"]*)"[^>]*id="posted_{gid}"',
)
NEXT_RES = (
    re.compile(r'<a[^>]*id="(?:dnext|unext)"[^>]*href="([^"]+)"', re.I),
    re.compile(r'<a[^>]*href="([^"]+)"[^>]*id="(?:dnext|unext)"', re.I),
)


def check_login(html, site_key):
    """返回 (是否登录, 诊断信息)"""
    low = html.lower()
    if "#favform" in html or 'id="favform"' in html:
        return True, "OK: 找到 #favform，收藏页正常"
    if "sad panda" in low or "sadpanda" in low:
        return False, "里站无权限：Igneous Cookie 无效或账号未开通 ExHentai"
    if "temporarily banned" in low or "quota" in low:
        return False, "疑似 IP 被限流/封禁（页面含 banned/quota 关键字）"
    if not html.strip():
        return False, "响应为空，Cookie 很可能无效"
    if "login" in low and len(html) < 20000:
        return False, "疑似未登录（页面疑似登录页）"
    return False, "未找到 #favform：可能登录失效、维护页或反爬页"


# ---- 访问状态分类：明确区分 IP 限流/封禁 vs Cookie 失效 ----
# 返回 (类别, 说明)；类别: ok | ip_limited | ip_banned | cookie_invalid | unknown
def classify_access(html, status_code, site_key="e", has_igneous=False, headers=None):
    """综合 HTTP 状态码 + 页面内容判断 EH 访问状态。

    判据优先级（状态码最可靠，页面内容辅助）：
      - HTTP 429 / Retry-After / "high request rate" → IP 限流（临时，等待恢复）
      - HTTP 403 / 封禁字样 → IP 封禁
      - sad panda 页：里站无 igneous → Cookie 问题；有 igneous 仍 panda → IP 封禁/账号问题
      - 登录页（无 favform 但有 login form）→ Cookie 失效
      - 有 favform → 正常
    """
    low = (html or "").lower()
    hdr = {k.lower(): str(v).lower() for k, v in (headers or {}).items()}

    # 1) 封禁/限流 explicitly 声明（最可靠，优先于登录判断——封禁页可能长得像正常页）
    if status_code == 429 or "retry-after" in hdr:
        return "ip_limited", "IP 请求频率超限（HTTP 429），等待一段时间后恢复"
    if any(k in low for k in ("high request rate", "too many requests", "request rate")):
        return "ip_limited", "EH 提示请求频率过高，IP 被临时限流"
    # 明确的封禁字样（不管是不是 sad panda 页）
    if any(k in low for k in ("temporarily banned", "your ip has been banned",
                              "access denied", "quota exceeded")):
        return "ip_banned", "EH 明确返回封禁页（banned/quota），IP 或账号被封"

    # 2) 登录正常（有收藏表单就是能用）
    if "#favform" in (html or "") or "id='favform'" in (html or "") or 'id="favform"' in (html or ""):
        return "ok", "登录正常，可访问收藏夹"

    # 3) sad panda 页（EH 特有的拒绝页）
    if "sad panda" in low or "sadpanda" in low:
        if site_key == "ex" and not has_igneous:
            return "cookie_invalid", "里站 sad panda：缺少 igneous Cookie 或账号未开通 ExHentai"
        return "unknown", "EH 返回 sad panda 页但无明确原因（可能 IP 封禁或账号异常）"

    if status_code == 403:
        return "ip_banned", "HTTP 403 拒绝访问，可能 IP 被封"

    # 4) Cookie 失效：登录页 / 空响应
    if not (html or "").strip():
        return "cookie_invalid", "响应为空，Cookie 很可能失效"
    if any(k in low for k in ("<form", "login", "sign in")) and len(html) < 20000:
        return "cookie_invalid", "EH 返回登录页，Cookie 已失效，需重新填写"

    return "unknown", "无法识别的响应（可能维护页/反爬页），建议检查 Cookie 与网络"


def parse_favorites(html):
    """从收藏页 HTML 提取 (gid, token, favcat) 列表"""
    items = {}
    for m in GALLERY_RE.finditer(html):
        gid, token = m.group(1), m.group(2)
        if gid not in items:
            items[gid] = {"gid": gid, "token": token, "favcat": ""}
    # 分类名来自 <div id="posted_{gid}" title="分类名">
    for gid, item in items.items():
        for pattern in POSTED_RES_TMPL:
            cat_match = re.search(pattern.format(gid=gid), html)
            if cat_match:
                item["favcat"] = cat_match.group(1)
                break
    return list(items.values())


def parse_favcats(html):
    """解析收藏页顶部的收藏夹分类列表（含空分类），返回 [{index,name,count}]"""
    cats = []
    # <div class="fp" onclick="...favcat=N'"> ... <div ...>N</div> ... <div ...>名称</div>
    for m in re.finditer(r'<div[^>]*class="fp"[^>]*onclick="[^"]*favcat=(\d+)[^"]*"[^>]*>(.*?)</div>\s*</div>', html, re.S | re.I):
        idx, block = m.group(1), m.group(2)
        # 分类名优先取 class="i" 的 title 属性
        nm = re.search(r'<div[^>]*class="i"[^>]*title="([^"]*)"', block, re.I)
        if not nm:
            nm = re.search(r'<div[^>]*title="([^"]*)"[^>]*class="i"', block, re.I)
        if nm:
            name = nm.group(1)
        else:
            texts = [re.sub(r'<[^>]+>', '', t).strip() for t in re.findall(r'<div[^>]*>(.*?)</div>', block, re.S)]
            texts = [t for t in texts if t and not t.isdigit()]
            name = texts[-1] if texts else ""
        cm = re.search(r'width:30px[^>]*>\s*(\d+)\s*</div>', block, re.S | re.I)
        if not cm:
            cm = re.search(r'<div[^>]*>\s*(\d+)\s*</div>', block, re.S | re.I)
        count = int(cm.group(1)) if cm else 0
        cats.append({"index": int(idx), "name": name or "(未命名)", "count": count})
    # 去重并按 index 排序（0=未分类）
    seen, out = set(), []
    for c in cats:
        if c["index"] not in seen:
            seen.add(c["index"])
            out.append(c)
    out.sort(key=lambda x: x["index"])
    return out


def favcat_action(site, cookie_str, gid, action):
    """对收藏夹执行操作：action='delete' 移除收藏，或 'favN' 移到分类 N。

    EH 收藏页用 POST favform：ddact=<action>&modifygids[]=<gid>
    返回 (成功, 说明)
    """
    import urllib.parse
    url = site["favorites"]
    data = urllib.parse.urlencode({
        "ddact": action,
        "modifygids[]": str(gid),
    }).encode("utf-8")
    req_sym = urllib.request.Request
    req = req_sym(
        url,
        data=data,
        headers={
            "User-Agent": UA,
            "Cookie": cookie_str,
            "Referer": url,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", errors="replace")
        ok, diag = check_login(body, site["key"])
        return (True, "操作成功") if ok else (False, diag or "操作后页面异常")
    except Exception as exc:
        return False, str(exc)


def find_next(html, page, host):
    """优先用 next= 游标，退回 page= 分页"""
    for pattern in NEXT_RES:
        m = pattern.search(html)
        if m:
            href = m.group(1).replace("&amp;", "&")
            return href if href.startswith("http") else host + "/" + href.lstrip("/"), "cursor"
    return None, "page"


def fetch_favorites_site(site, opts, cookie_str):
    """抓取单个站点的收藏列表，返回 (items, login_ok, diag)"""
    all_items, seen_gids = [], set()
    page = 0
    url = site["favorites"] + "?inline_set=dm_e"
    login_ok, diag = True, ""

    for _ in range(opts["max_pages"]):
        print(f"  [抓取] {url}")
        try:
            final_url, html = http_get(url, cookie_str, site["host"])
        except urllib.error.HTTPError as exc:
            print(f"    [失败] HTTP {exc.code}")
            login_ok, diag = False, f"HTTP {exc.code}"
            break
        except Exception as exc:
            print(f"    [失败] {exc}")
            login_ok, diag = False, str(exc)
            break

        if opts["dump_html"]:
            Path(f"probe_{site['key']}_page_{page}.html").write_text(html, encoding="utf-8")

        login_ok, diag = check_login(html, site["key"])
        print(f"    [登录] {diag}")
        if not login_ok:
            print(f"    [最终 URL] {final_url}")
            break

        items = parse_favorites(html)
        new = [i for i in items if i["gid"] not in seen_gids]
        print(f"    [解析] 本页画廊 {len(items)} 个，新增 {len(new)} 个")
        all_items.extend(new)
        seen_gids.update(i["gid"] for i in new)

        if not new:
            print("    [停止] 没有新条目，可能已到最后一页")
            break

        page += 1
        next_url, mode = find_next(html, page, site["host"])
        if next_url is None:
            print("    [停止] 未找到下一页链接")
            break
        url = next_url
        time.sleep(opts["delay"])

    return all_items, login_ok, diag


def fetch_metadata(gidlist, site, cookie_str, sample_size):
    """gdata API 每次最多 25 条，分批取 thumb/title 验证封面墙数据源"""
    result = {}
    for i in range(0, len(gidlist), 25):
        batch = [[g["gid"], g["token"]] for g in gidlist[i : i + 25]]
        payload = {"method": "gdata", "gidlist": batch, "namespace": 1}
        try:
            resp = http_post_json(site["api"], payload, cookie_str, site["host"])
        except Exception as exc:
            result["__error__"] = f"gdata 请求失败: {exc}"
            break
        for meta in resp.get("gmetadata", []):
            if "error" not in meta:
                result[str(meta["gid"])] = {
                    "title": meta.get("title", ""),
                    "title_jpn": meta.get("title_jpn", ""),
                    "thumb": meta.get("thumb", ""),
                    "filecount": meta.get("filecount", ""),
                    "category": meta.get("category", ""),
                }
        time.sleep(0.6)
    return result


def probe_site(site, opts):
    cookie_str = cookie_header(site["cookies"])
    print(f"\n=== {site['label']} ===")
    print(f"收藏页: {site['favorites']}")
    print(f"API:    {site['api']}")
    print(f"页数上限: {opts['max_pages']}（验证用，刻意压低，避免触发风控）")

    items, login_ok, diag = fetch_favorites_site(site, opts, cookie_str)
    result = {
        "label": site["label"],
        "favorites_url": site["favorites"],
        "api_url": site["api"],
        "login_ok": login_ok,
        "diagnosis": diag,
        "gallery_count": len(items),
    }

    if not items:
        print("  [结论] 该站抓取链路未跑通，把诊断信息发我就行")
        return result

    cats = {}
    for item in items:
        name = item["favcat"] or "(未分类)"
        cats[name] = cats.get(name, 0) + 1
    print("  收藏分类分布:")
    for name, count in sorted(cats.items(), key=lambda x: -x[1]):
        print(f"    - {name}: {count}")
    result["categories"] = cats
    result["sample_galleries"] = items[: opts["sample_size"]]

    sample = items[: opts["sample_size"]]
    print(f"  [验证] 调用 {site['label']} gdata API 取元数据/封面（样本 {len(sample)} 条）...")
    metadata = fetch_metadata(sample, site, cookie_str, opts["sample_size"])
    if "__error__" in metadata:
        print(f"    [失败] {metadata['__error__']}")
    else:
        print(f"    [成功] 取回 {len(metadata)} 条元数据")
        for gid, meta in list(metadata.items())[:3]:
            print(f"    - gid={gid} 标题={meta['title'][:40]}...")
            print(f"      封面={'有' if meta['thumb'] else '无'}  页数={meta['filecount']}")
    result["metadata_sample"] = metadata
    return result


def check_proxy(proxy_url, timeout=12, retries=3):
    """验证代理能否出海。Clash 切节点时偶发 TLS 抖动，故重试几次再判死。"""
    if not proxy_url:
        return True, "直连模式，跳过代理自检"

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )
    last_err = ""
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                "https://api.ipify.org?format=json",
                headers={"User-Agent": UA},
            )
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            ip = data.get("ip", "?")
            # 只显示 IP 前缀，不回显完整出口 IP
            return True, f"代理出海正常（出口 IP: {ip[:3]}***，第 {attempt} 次尝试成功）"
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
            return False, f"代理自检失败: {last_err} —— 检查节点是否可用"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:60]}"
            if attempt < retries:
                time.sleep(1.0)
    return False, f"代理自检失败（重试 {retries} 次）: {last_err} —— 检查 Clash 节点"


def main():
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).with_name("cookies.json"))
    sites, opts = load_config(cfg_path)

    print("=== EH 收藏抓取可行性验证（表站 + 里站）===")
    print(f"配置文件: {cfg_path}")
    print(f"启用站点: {', '.join(s['label'] for s in sites)}")

    proxy_mode = install_proxy(opts["proxy"])
    print(f"网络模式: {proxy_mode}")
    if opts["proxy"]:
        ok, msg = check_proxy(opts["proxy"])
        print(f"[代理自检] {msg}")
        if not ok:
            print("[中止] 代理不通，请先修好代理再跑，避免长时间超时")
            return

    reports = [probe_site(site, opts) for site in sites]

    out = Path(__file__).with_name("probe_report.json")
    out.write_text(
        json.dumps({"sites": reports}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n=== 完成，报告已写入 {out} ===")


if __name__ == "__main__":
    main()
