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


def get_all_pages(site, gid, token, cookie_str, progress=None, heartbeat=None,
                  cache_dir=None, cache_ttl=24 * 3600, concurrency=3, throttle=0.3):
    """抓取画廊全部图片页（EH 每页只显示 20 个缩略图，需翻页）
    progress: 回调 (已翻页数, 已收集图片数)，让前端显示"抓列表 x 页"
    heartbeat: 心跳回调，翻页期间定期打卡，避免看门狗误判卡死
    cache_dir/caches_ttl: 页数列表缓存（24h 内复用，过期删除重抓），避免1165页画廊每次翻59页
    """
    import re
    import json as _json
    from pathlib import Path as _Path

    # ---- 页数列表缓存：24h 内直接复用，过期删除重抓 ----
    cache_file = None
    if cache_dir:
        cache_file = _Path(cache_dir) / f"{gid}.json"
        try:
            if cache_file.exists() and time.time() - cache_file.stat().st_mtime < cache_ttl:
                cached = _json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(cached, list) and cached:
                    print(f"[缓存] {gid}: 复用页数列表 {len(cached)} 页（<24h）")
                    if progress:
                        progress(0, len(cached))
                    return cached
            elif cache_file.exists():
                cache_file.unlink(missing_ok=True)  # 过期删除（懒删除）
        except (OSError, ValueError, TypeError):
            pass  # 缓存损坏则忽略，走正常抓取

    all_pages, seen, seen_lock = [], set(), __import__("threading").Lock()

    def fetch_list_page(p):
        """抓一页缩略图列表 HTML（带重试），返回 html 或 None"""
        url = f"{site['host']}/g/{gid}/{token}/" + (f"?p={p}" if p else "")
        for attempt in range(3):
            if heartbeat:
                heartbeat()
            try:
                _, html = probe.http_get(url, cookie_str, site["host"])
                return html
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise GalleryGone(f"画廊已从 EH 删除（404）: gid={gid}") from exc
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
            except Exception:
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
        return None

    def collect(html):
        """解析 html 里的图片页条目，线程安全去重"""
        if not html:
            return
        for pg in parse_gallery_pages(html):
            with seen_lock:
                if pg["page"] not in seen:
                    seen.add(pg["page"])
                    all_pages.append(pg)

    # 先串行抓第 0 页，解析总页数（EH 分页 HTML 里有 ?p=N 链接）
    if progress:
        progress(1, 0)
    html0 = fetch_list_page(0)
    collect(html0)
    total_pages = 0
    if html0:
        ps = [int(x) for x in re.findall(r"[?&]p=(\d+)", html0)]
        total_pages = max(ps) if ps else 0

    if total_pages > 0 and concurrency > 1:
        # 并发抓 1..total_pages（带节流），失败页最后串行补抓
        from concurrent.futures import ThreadPoolExecutor, as_completed
        failed = []
        done = 0
        with ThreadPoolExecutor(max_workers=concurrency) as ex:
            fut_map = {}
            for p in range(1, total_pages + 1):
                if heartbeat:
                    heartbeat()
                fut_map[ex.submit(fetch_list_page, p)] = p
                if throttle > 0:
                    time.sleep(throttle)
            for fut in as_completed(fut_map):
                p = fut_map[fut]
                done += 1
                if progress:
                    progress(done + 1, len(all_pages))
                try:
                    collect(fut.result())
                except GalleryGone:
                    raise
                except Exception:
                    failed.append(p)
        # 串行补抓失败页
        for p in failed:
            if heartbeat:
                heartbeat()
            collect(fetch_list_page(p))
        print(f"[抓页] {gid}: 并发{concurrency}抓 {total_pages+1} 页，补抓 {len(failed)} 页")
    else:
        # 兜底：解析不到总页数则串行翻页（原逻辑）
        p = 1
        last_html = html0
        while last_html:
            if progress:
                progress(p + 1, len(all_pages))
            h = fetch_list_page(p)
            if not h:
                break
            collect(h)
            # 靠"下一页链接"判断是否继续（抓完第p页，检查有无指向p+1的链接）
            if not re.search(r"[?&]p=%d\b" % (p + 1), h):
                break
            last_html = h
            p += 1
            if p > 500:
                break
    all_pages.sort(key=lambda x: x["page"])
    # 写入缓存（失败不影响主流程）
    if cache_file:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(_json.dumps(all_pages, ensure_ascii=False), encoding="utf-8")
            print(f"[缓存] {gid}: 页数列表已缓存 {len(all_pages)} 页（24h）")
        except OSError:
            pass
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


def download_gallery(site, gid, token, cookie_str, dest_zip, quality="original", progress=None, delay=0.15, cancel=None, workers=2, heartbeat=None, io_guard=None, use_fadvise=False, list_progress=None, pages_cache_dir=None, concurrency=3, throttle=0.3):
    """下载整个画廊并打包为 zip（并发加速），返回 (成功图片数, 总页数)

    workers: 并发下载线程数（默认 2；调高更快但更易触发风控）
    delay: 每个任务启动前的间隔（并发下作用于任务提交节奏）
    """
    if quality not in ("original", "standard"):
        quality = "original"
    import zipfile
    from concurrent.futures import ThreadPoolExecutor, as_completed

    pages = get_all_pages(site, gid, token, cookie_str,
                          progress=list_progress, heartbeat=heartbeat,
                          cache_dir=pages_cache_dir,
                          concurrency=concurrency, throttle=throttle)
    if not pages:
        raise RuntimeError("未解析到任何图片页（画廊可能已删除或需要登录）")

    total = len(pages)
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dest_zip.with_suffix(".zip.tmp")
    # 清理旧版残留的 zip.tmp（新方案用独立文件目录，不再需要）
    if tmp_zip.exists():
        tmp_zip.unlink(missing_ok=True)
    # 独立文件目录：每张图一个文件，抗容器重启（zip中央目录在SIGKILL时可能没落盘）
    pages_dir = dest_zip.parent / f"{gid}_pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    done_count = 0
    ok = 0
    workers = max(1, min(16, int(workers)))

    import re as _re
    bytes_done = 0  # 累计已下载字节数，用于计算实时速度

    # ---- 断点续传：扫描独立文件目录里已下载的页 ----
    existing_pages = set()
    for f in pages_dir.iterdir():
        m = _re.match(r"^(\d+)\.", f.name)
        if m and f.is_file() and f.stat().st_size > 100:
            existing_pages.add(int(m.group(1)))
            bytes_done += f.stat().st_size
    resume_mode = bool(existing_pages)
    if resume_mode:
        print(f"[续传] {gid}: 已有 {len(existing_pages)}/{total} 页，跳过已下载")

    pages_todo = [p for p in pages if p["page"] not in existing_pages]
    done_count = len(existing_pages)
    if resume_mode and progress:
        progress(done_count, total, bytes_done)

    # 下载每张图 → 存成独立文件（不打包，抗重启）
    if pages_todo:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            pending = set()
            it = iter(pages_todo)
            def submit_next():
                for p in it:
                    if cancel and cancel():
                        raise InterruptedError("用户取消")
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
                        # 立即落盘为独立文件（原子写：先写 .tmp 再 rename，避免半截文件）
                        page_file = pages_dir / f"{page_num:04d}{ext}"
                        tmp_page = page_file.with_suffix(".part")
                        tmp_page.write_bytes(data)
                        tmp_page.replace(page_file)
                        if use_fadvise:
                            import fadvise as _fadvise
                            _fadvise.dontneed(page_file)  # 回收脏页，避免集中 writeback
                        bytes_done += len(data)
                        ok += 1
                        del r, data, tmp_page
                    if progress:
                        progress(done_count, total, bytes_done)
                    submit_next()

    final_ok = ok + len(existing_pages)
    if final_ok == 0:
        raise RuntimeError("所有图片下载失败")

    # 全部下载完成 → 打包成 zip（STORED 无压缩，文件名带4位页码供阅读器排序）
    # 打包也纳入 IO 背压：每写 50 个文件检查一次
    with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_STORED) as zf:
        packed = 0
        for f in sorted(pages_dir.iterdir()):
            m = _re.match(r"^(\d+)\.", f.name)
            if not m or not f.is_file():
                continue
            if cancel and cancel():
                raise InterruptedError("用户取消（打包中）")
            if io_guard and packed % 50 == 0:
                io_guard.wait_if_needed(cancel=cancel)
            zf.write(f, arcname=f.name)
            packed += 1
    tmp_zip.replace(dest_zip)
    # 打包成功后删除独立文件目录（释放空间）
    import shutil as _shutil
    _shutil.rmtree(pages_dir, ignore_errors=True)
    return final_ok, total
