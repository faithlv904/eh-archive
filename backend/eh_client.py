"""EH 抓取客户端：双站收藏列表 + 封面下载 + 元数据

复用 probe.py 中已验证的真实 HTML 解析逻辑（#favform 登录校验、
.itg 画廊解析、next= 游标翻页、gdata API 取元数据）。
"""

import html as html_mod
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# 让 backend/ 能 import 同级的 probe.py（位于上级目录）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import probe  # noqa: E402

SITE_PRESETS = probe.SITE_PRESETS
ALL_COOKIE_KEYS = probe.ALL_COOKIE_KEYS


def install_proxy(proxy_url):
    return probe.install_proxy(proxy_url)


def check_proxy(proxy_url):
    return probe.check_proxy(proxy_url)


def cookie_header(cookies):
    return probe.cookie_header(cookies)


def fetch_all_favorites(site, cookie_str, opts, progress=None):
    """抓全站所有收藏（翻页直到无新条目），返回去重后的画廊列表。

    progress: 可选回调 progress(page, count) 用于前端进度展示
    """
    all_items, seen = [], set()
    page = 0
    url = site["favorites"] + "?inline_set=dm_e"
    max_pages = int(opts.get("max_pages", 0)) or 10000  # 0 表示不限
    delay = float(opts.get("delay", 1.5))

    while page < max_pages:
        if progress:
            progress(page, len(all_items))
        try:
            final_url, page_html = probe.http_get(url, cookie_str, site["host"])
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code} @ {url}") from exc
        except Exception as exc:
            raise RuntimeError(f"请求失败 @ {url}: {exc}") from exc

        ok, diag = probe.check_login(page_html, site["key"])
        if not ok:
            raise RuntimeError(f"登录校验失败: {diag}")

        items = probe.parse_favorites(page_html)
        new = [i for i in items if i["gid"] not in seen]
        for it in new:
            it["site"] = site["key"]
        all_items.extend(new)
        seen.update(i["gid"] for i in new)

        # 优先用 next 游标，再退回 page= 分页
        next_url, _ = probe.find_next(page_html, page + 1, site["host"])
        if not new or next_url is None:
            break
        url = next_url
        page += 1
        time.sleep(delay)

    return all_items


def fetch_metadata(gidlist, site, cookie_str, batch_size=25):
    """gdata 批量取元数据；返回 {gid: meta}，title 做 HTML 实体反转义"""
    result = {}
    for i in range(0, len(gidlist), batch_size):
        batch = [[g["gid"], g["token"]] for g in gidlist[i : i + batch_size]]
        payload = {"method": "gdata", "gidlist": batch, "namespace": 1}
        try:
            resp = probe.http_post_json(site["api"], payload, cookie_str, site["host"])
        except Exception as exc:
            result["__error__"] = f"gdata 请求失败: {exc}"
            break
        for meta in resp.get("gmetadata", []):
            if "error" in meta:
                continue
            title = html_mod.unescape(meta.get("title", ""))
            title_jpn = html_mod.unescape(meta.get("title_jpn", ""))
            result[str(meta["gid"])] = {
                "title": title,
                "title_jpn": title_jpn,
                "thumb": meta.get("thumb", ""),
                "filecount": meta.get("filecount", ""),
                "category": meta.get("category", ""),
                "posted": meta.get("posted", ""),
                "rating": meta.get("rating", ""),
                "tags": meta.get("tags", []),
            }
        time.sleep(0.6)
    return result


def download_cover(url, dest, cookie_str, referer, timeout=30):
    """下载封面到本地 dest；失败返回 False（不抛异常，不阻塞主流程）"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": probe.UA, "Cookie": cookie_str, "Referer": referer},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
        if not data or len(data) < 100:
            return False
        dest.write_bytes(data)
        return True
    except Exception:
        return False



def parse_gallery_pages(html):
    """从画廊页提取所有图片页链接（形如 /s/{ptoken}/{gid}-{page}）"""
    import re
    pattern = re.compile(r'/s/([0-9a-f]+)/(\d+)-(\d+)', re.I)
    seen, pages = set(), []
    for m in pattern.finditer(html):
        ptoken, gid, page = m.group(1), m.group(2), int(m.group(3))
        key = (ptoken, page)
        if key not in seen:
            seen.add(key)
            pages.append({"ptoken": ptoken, "gid": gid, "page": page})
    pages.sort(key=lambda x: x["page"])
    return pages


def get_gallery_page_token(site, gid, token, page, cookie_str):
    """进入某一图片页，从 HTML 中提取原图 URL 与 nl 入口参数"""
    page_url = f"{site['host']}/s/{token}/{gid}-{page}"
    _, html = probe.http_get(page_url, cookie_str, site["host"])
    # 原图链接：https://.../fullimg.php?gid=...&page=...&key=...&t=...
    import re
    m = re.search(r'(https?://[^\s"\']*fullimg\.php\?[^\s"\']+)', html)
    original = m.group(1).replace("&amp;", "&") if m else ""
    # 展示图（标准画质，通常 1280x，额度消耗小）
    # EH 图片页的 <img id="img"> 才是正图，前面几个是站点图标
    m2 = re.search(r'<img[^>]+id="img"[^>]+src="([^"]+)"', html, re.I)
    if not m2:
        m2 = re.search(r'<img[^>]+src="([^"]+)"[^>]+id="img"', html, re.I)
    if not m2:
        # 退而求其次：找 hath.network 或 e-hentai.org/r/ 的图片链接
        m2 = re.search(r'(https?://[^"\']+(?:hath\.network|e-hentai\.org/r/)[^"\']+\.(?:jpg|png|webp)[^"\']*)', html, re.I)
    display = m2.group(1).replace("&amp;", "&") if m2 else ""
    return {"original": original, "display": display}


def fetch_page_image(site, gid, token, page, cookie_str, quality="standard"):
    """在线观看：取画廊某一页的图片，返回 (bytes, content_type)。

    用标准画质（额度消耗小）；原图仅在 quality=original 且可用时用。
    """
    import urllib.request
    # token 是画廊 token；需要先拿到该页的 ptoken（EH 每页 20 个缩略图，需翻页）
    pages = get_all_pages(site, gid, token, cookie_str)
    if not pages:
        raise RuntimeError("未解析到图片页")
    target = next((p for p in pages if p["page"] == page), None)
    if not target:
        raise RuntimeError(f"页码 {page} 超出范围（共 {len(pages)} 页）")
    info = get_gallery_page_token(site, gid, target["ptoken"], page, cookie_str)
    img_url = info["original"] if (quality == "original" and info["original"]) else (info["display"] or info["original"])
    if not img_url:
        raise RuntimeError("未找到图片地址")
    req = urllib.request.Request(
        img_url,
        headers={"User-Agent": probe.UA, "Cookie": cookie_str, "Referer": site["host"]},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read()
        ctype = resp.headers.get("Content-Type", "")
    if len(data) < 100:
        raise RuntimeError("图片内容为空")
    if "webp" in img_url.lower() or "webp" in ctype:
        ct = "image/webp"
    elif "png" in img_url.lower() or "png" in ctype:
        ct = "image/png"
    else:
        ct = "image/jpeg"
    return data, ct


def download_archive_file(url, dest, cookie_str, referer, progress=None, timeout=300):
    """下载归档 zip 到本地文件（URL 来自 archive_request）"""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": probe.UA, "Cookie": cookie_str, "Referer": referer},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = int(resp.headers.get("Content-Length", 0))
        done = 0
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress and total:
                    progress(done, total)
    return dest


def archive_info(site, gid, token, cookie_str):
    """查询 EH 归档下载的价格和大小（不扣费）。
    返回 {available, original:{gp,size}, resampled:{gp,size}, credits, error}
    """
    import re
    url = f"{site['host']}/archiver.php?gid={gid}&token={token}"
    try:
        _, html = probe.http_get(url, cookie_str, site["host"])
    except Exception as exc:
        return {"available": False, "error": str(exc)}
    # 归档区块：float:left = 原图，float:right = 1280x 重采样；大小在区块末尾
    costs = re.findall(r'Download Cost:.*?<strong>([\d,]+)\s*GP', html, re.I)
    sizes = re.findall(r'Estimated Size:.*?<strong>([\d.,]+)\s*MiB', html, re.I)
    def make(i):
        if i >= len(costs):
            return None
        return {"gp": int(costs[i].replace(",", "")),
                "size_mib": float(sizes[i]) if i < len(sizes) else 0}
    # 按 dltype 出现顺序对应 org/res
    org_idx = html.find('name="dltype" value="org"')
    res_idx = html.find('name="dltype" value="res"')
    def parse_block(dltype):
        idx = org_idx if dltype == "org" else res_idx
        if idx < 0:
            return None
        return make(0) if dltype == "org" else make(1)
    return {
        "available": True,
        "original": parse_block("org"),
        "resampled": parse_block("res"),
        "url": url,
    }


def archive_request(site, gid, token, cookie_str, dltype="res"):
    """确认并请求归档下载（**会扣费/Credits**！调用前必须用户确认）。
    返回 (下载链接, 说明)；EH 扣费后页面给出 zip 下载链接。
    """
    import urllib.parse
    import re
    url = f"{site['host']}/archiver.php?gid={gid}&token={token}"
    label = "Download Original Archive" if dltype == "org" else "Download Resample Archive"
    # EH 流程：POST dlcheck=... 即确认扣费，页面刷新出下载链接
    data = urllib.parse.urlencode({"dltype": dltype, "dlcheck": label}).encode()
    req = urllib.request.Request(
        url, data=data,
        headers={"User-Agent": probe.UA, "Cookie": cookie_str,
                 "Referer": url, "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    # 找下载链接：常见 archiver.php?...&dl=... 或 download.php / hath.network
    for pat in (
        r'href="(https?://[^"]*(?:archiver\.php|download\.php)[^"]*dl=[^"]*)"',
        r'href="(https?://[^"]+\.zip[^"]*)"',
        r'(https?://[^"\']*(?:hath\.network|ehgt\.org)[^"\']*\.zip[^"\']*)',
    ):
        m = re.search(pat, html, re.I)
        if m:
            return m.group(1).replace("&amp;", "&"), "已获取归档下载链接"
    # 检查是否有错误提示（如 GP 不足）
    low = html.lower()
    if "insufficient" in low or "not enough" in low:
        raise RuntimeError("GP/Credits 不足，无法下载归档")
    if "archive download" in low and "cost" in low:
        raise RuntimeError("归档未确认扣费，请重试")
    raise RuntimeError("未能解析归档下载链接（EH 页面结构可能变化）")


class GalleryGone(Exception):
    """画廊已从 EH 删除（HTTP 404）——永久失败，无需重试"""


def get_all_pages(site, gid, token, cookie_str, progress=None):
    """抓取画廊全部图片页（EH 每页只显示 20 个缩略图，需翻页）"""
    import re
    all_pages, seen = [], set()
    p = 0
    while True:
        url = f"{site['host']}/g/{gid}/{token}/" + (f"?p={p}" if p else "")
        html = ""
        for attempt in range(3):
            try:
                _, html = probe.http_get(url, cookie_str, site["host"])
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise GalleryGone(f"画廊已从 EH 删除（404）: gid={gid}") from exc
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                else:
                    raise
            except Exception:
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                else:
                    raise
        pages = parse_gallery_pages(html)
        for pg in pages:
            key = pg["page"]
            if key not in seen:
                seen.add(key)
                all_pages.append(pg)
        if progress:
            progress(len(all_pages), p + 1)
        # 判断是否还有下一页：<a href="...?p=p+1"
        if not re.search(r'[?&]p=%d\b' % (p + 1), html):
            break
        p += 1
        time.sleep(0.2)
        if p > 500:  # 安全上限（500×20=10000 页）；旧值50导致1165页画廊被截断到1020
            break
    all_pages.sort(key=lambda x: x["page"])
    return all_pages


def _download_one_page(site, gid, p, cookie_str, quality, retries=2, heartbeat=None):
    """下载单页图片，返回 (page, ext, data)；失败重试后返回 None
    heartbeat: 每次开始下载/重试时调用，用于看门狗判断「还活着」
    """
    import random
    for attempt in range(retries + 1):
        if heartbeat:
            heartbeat()  # 心跳：单页开始下载/重试都算活动
        try:
            info = get_gallery_page_token(site, gid, p["ptoken"], p["page"], cookie_str)
            img_url = info["original"] if (quality == "original" and info["original"]) else (info["display"] or info["original"])
            if not img_url:
                return None
            req = urllib.request.Request(
                img_url,
                headers={"User-Agent": probe.UA, "Cookie": cookie_str, "Referer": site["host"]},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
            if len(data) < 100:
                return None
            ext = ".webp" if "webp" in img_url.lower() else ".jpg"
            return p["page"], ext, data
        except Exception:
            if attempt < retries:
                time.sleep(1.2 * (attempt + 1) + random.random() * 0.5)
    return None


def download_gallery(site, gid, token, cookie_str, dest_zip, quality="original", progress=None, delay=0.15, cancel=None, workers=2, heartbeat=None, io_guard=None):
    """下载整个画廊并打包为 zip（并发加速），返回 (成功图片数, 总页数)

    workers: 并发下载线程数（默认 2；调高更快但更易触发风控）
    delay: 每个任务启动前的间隔（并发下作用于任务提交节奏）
    """
    if quality not in ("original", "standard"):
        quality = "original"
    import zipfile
    from concurrent.futures import ThreadPoolExecutor, as_completed

    pages = get_all_pages(site, gid, token, cookie_str)
    if not pages:
        raise RuntimeError("未解析到任何图片页（画廊可能已删除或需要登录）")

    total = len(pages)
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dest_zip.with_suffix(".zip.tmp")
    done_count = 0
    ok = 0
    workers = max(1, min(16, int(workers)))

    # 边下边写：图片完成立即写入 zip，内存里最多只留 workers 张图。
    # 旧实现把所有图片攒在 results 字典里最后统一写，1020 页原图会吃几个 GB 内存导致 OOM。
    # 文件名带 4 位页码，阅读器按文件名排序即可，zip 内物理顺序不影响阅读。
    import threading as _threading
    import re as _re
    zip_lock = _threading.Lock()
    bytes_done = 0  # 累计已下载字节数，用于计算实时速度

    # ---- 断点续传：复用 .zip.tmp 里已下载的页 ----
    existing_pages = set()
    resume_mode = False
    if tmp_zip.exists() and tmp_zip.stat().st_size > 0:
        try:
            with zipfile.ZipFile(tmp_zip, "r") as zf_old:
                # 不调 testzip()——它会对1.25GB内容做全量CRC校验，
                # 在IO脆弱的小机器上既慢又可能因中断误判损坏、删掉进度。
                # 只读中央目录（namelist）判断结构完整即可，数据完整性由
                # 后续 OneDrive 上传 + 最终校验保证。
                for name in zf_old.namelist():
                    m = _re.match(r"^(\d+)\.", name)
                    if m:
                        existing_pages.add(int(m.group(1)))
                        bytes_done += zf_old.getinfo(name).file_size
                resume_mode = bool(existing_pages)
                if resume_mode:
                    print(f"[续传] {gid}: 已有 {len(existing_pages)}/{total} 页，跳过已下载")
        except (zipfile.BadZipFile, OSError) as exc:
            print(f"[续传] {gid}: zip.tmp 无法读取({exc})，放弃续传从头下载")
        if not resume_mode:
            tmp_zip.unlink(missing_ok=True)
            bytes_done = 0

    pages_todo = [p for p in pages if p["page"] not in existing_pages]
    done_count = len(existing_pages)  # 进度从已下载数开始
    # 续传时立即上报初始进度，否则前端在第一页下载完成前一直显示 0%
    if resume_mode and progress:
        progress(done_count, total, bytes_done)

    # WEBP/JPG 已是压缩格式，DEFLATE 几乎无收益却持续吃 CPU+IO；
    # 小磁盘机器上压缩 1GB+ 动图合集会把 IO 队列打满。改用 STORED 直接存字节。
    # 续传时用 'a' 追加模式（保留已有页），否则 'w' 新建。
    zip_mode = "a" if resume_mode else "w"
    if pages_todo:
        with zipfile.ZipFile(tmp_zip, zip_mode, zipfile.ZIP_STORED) as zf:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                pending = set()
                it = iter(pages_todo)
                def submit_next():
                    for p in it:
                        if cancel and cancel():
                            raise InterruptedError("用户取消")
                        # IO 背压：系统 IO 压力大时暂停提交新下载，等缓解再继续
                        if io_guard:
                            io_guard.wait_if_needed(cancel=cancel)
                        fut = ex.submit(_download_one_page, site, gid, p, cookie_str, quality, 2, heartbeat)
                        pending.add(fut)
                        if delay > 0:
                            time.sleep(delay)
                        return True
                    return False
                for _ in range(workers):
                    if not submit_next():
                        break
                while pending:
                    finished = as_completed(list(pending))
                    for fut in finished:
                        r = fut.result()
                        pending.discard(fut)
                        done_count += 1
                        if r:
                            page_num, ext, data = r
                            bytes_done += len(data)
                            with zip_lock:
                                zf.writestr(f"{page_num:04d}{ext}", data)
                            ok += 1
                            del r, data  # 立即释放内存
                        if progress:
                            progress(done_count, total, bytes_done)
                        submit_next()
    else:
        # 全部页已在 tmp 中（上次下完但没 rename），直接接续完成
        ok = len(existing_pages)
        if progress:
            progress(total, total, bytes_done)
    final_ok = ok + len(existing_pages)  # 本次新下载 + 续传复用
    if final_ok == 0:
        tmp_zip.unlink(missing_ok=True)
        raise RuntimeError("所有图片下载失败")
    tmp_zip.replace(dest_zip)
    return final_ok, total
