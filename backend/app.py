#!/usr/bin/env python3
"""eh-archive 后端 API（零第三方依赖，Python 3.8+）

启动：
    python backend/app.py                # 默认双栈（::），localhost 与 127.0.0.1 都可连
    python backend/app.py 0.0.0.0 8765   # 服务器/Docker 监听 IPv4 公网

API 列表：
    GET  /api/config          获取当前配置（Cookie 打码）
    POST /api/config/cookie   更新某站点 Cookie（body: {site, cookies}）
    POST /api/config/schedule 更新定时同步设置（body: {enabled, interval_hours}）
    GET  /api/galleries       所有画廊（前端建内存索引）
    GET  /api/stats           统计
    POST /api/sync            触发全量同步（异步任务）
    GET  /api/task            当前任务状态
    GET  /api/cover/{gid}     封面图片（本地文件）
    POST /api/download/{gid}  触发该画廊下载到本地 zip（占位）
    GET  /api/onedrive/auth   OneDrive OAuth 授权链接（域名+公共凭据返回 manual=true）
    GET  /api/onedrive/callback  OAuth 回调
    POST /api/onedrive/manual-code  手动粘贴授权码换令牌（域名+公共凭据）
    GET  /api/onedrive/status OneDrive 连接状态
    POST /api/onedrive/upload/{gid}  转存单个画廊到 OneDrive
    POST /api/onedrive/upload-all    批量转存未同步画廊
    GET  /                    前端页面
"""

import json
import mimetypes
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import eh_client
import probe
import store
import onedrive
import auth
import diagnostics
import oauth_callback
import eh_account
import sync_history

ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = ROOT / "data"
# 配置放进 data 目录：部署时只需挂载一个 data 卷，应用自动创建默认配置
CONFIG_PATH = DATA_ROOT / "config.json"
LEGACY_CONFIG_PATH = ROOT / "cookies.json"  # 兼容旧部署
FRONTEND_DIR = ROOT / "frontend"

# 全局任务状态（进程内，重启即清空；不影响已落盘的数据）
TASK = {
    "running": False,
    "type": None,
    "page": 0,
    "count": 0,
    "total": 0,
    "stage": "",
    "percent": 0,
    "message": "",
    "started_at": None,
    "error": None,
    "cancel_requested": False,
    "label": "",
    "queue_pos": 0,
    "method": "",          # 转存方式：pages_original / pages_standard / archive_res / archive_org
    "tracks": {},          # 双轨状态：{download:{gid,title,stage,percent}, upload:{...}}
}
TASK_LOCK = threading.Lock()

# 任务队列：等待执行的任务 [{id, type, label, target}]
TASK_QUEUE = []
QUEUE_LOCK = threading.Lock()
QUEUE_SEQ = {"n": 0}

# 定时调度状态
SCHED = {
    "enabled": False,
    "interval_hours": 24,
    "last_run": None,
    "next_run": None,
    "thread": None,
}
SCHED_LOCK = threading.Lock()


def load_cfg():
    # 新路径优先；旧部署的 cookies.json 作为兼容回退
    path = CONFIG_PATH if CONFIG_PATH.exists() else LEGACY_CONFIG_PATH
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_cfg(cfg):
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    store.atomic_write_json(CONFIG_PATH, cfg)


def mask(value):
    if not value:
        return ""
    s = str(value)
    return s[:3] + "*" * max(0, min(len(s) - 3, 8)) if len(s) > 6 else "***"


def mask_proxy(value):
    """代理 URL 脱敏：只保留 scheme + host + port，去掉 user:pass"""
    if not value:
        return ""
    try:
        from urllib.parse import urlparse
        p = urlparse(value if "://" in value else "http://" + value)
        host = p.hostname or ""
        port = f":{p.port}" if p.port else ""
        return f"{p.scheme or 'http'}://{host}{port}" if host else "(已配置)"
    except Exception:
        return "(已配置)"


def app_version():
    """当前代码版本（CI 通过 APP_VERSION 传入 commit hash）"""
    ver = os.environ.get("APP_VERSION", "").strip()
    if not ver:
        vf = ROOT / "VERSION"
        ver = vf.read_text(encoding="utf-8").strip() if vf.exists() else "dev"
    return ver[:12]


def init_runtime():
    """启动时安装代理 + 自动创建数据目录与默认配置（零手动部署）"""
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    # 首次启动：自动从示例生成空配置，用户可在设置页填 Cookie
    if not CONFIG_PATH.exists() and not LEGACY_CONFIG_PATH.exists():
        example = ROOT / "cookies.example.json"
        default = json.loads(example.read_text(encoding="utf-8")) if example.exists() else {}
        # 清掉示例里的占位文字，避免误当成有效 Cookie
        # 从 cookies.example.json 生成时，所有 cookie 值都是占位说明，一律清空
        for site in (default.get("sites") or {}).values():
            cookies = site.get("cookies") or {}
            for k in list(cookies):
                cookies[k] = ""
        # client_secret 是公开凭据，保留示例值（非敏感）
        store.atomic_write_json(CONFIG_PATH, default)
        print("[启动] 已自动生成默认配置 data/config.json（请在设置页填 Cookie）")
    elif LEGACY_CONFIG_PATH.exists() and not CONFIG_PATH.exists():
        # 旧部署：把 cookies.json 迁移到 data/config.json（保留原文件不动）
        try:
            store.atomic_write_json(CONFIG_PATH, json.loads(LEGACY_CONFIG_PATH.read_text(encoding="utf-8")))
            print("[启动] 已迁移 cookies.json → data/config.json")
        except (OSError, ValueError):
            pass

    cfg = load_cfg()
    proxy = cfg.get("proxy", "")
    mode = eh_client.install_proxy(proxy)
    print(f"[启动] 网络模式: {mode}")
    print(f"[启动] 数据目录: {DATA_ROOT}")
    print(f"[启动] 版本: {app_version()}")
    # 账号初始化：优先用环境变量（容器部署零手动），否则打印令牌
    env_user = os.environ.get("EH_USER", "").strip()
    env_pass = os.environ.get("EH_PASSWORD", "").strip()
    if not auth.is_configured() and env_user and env_pass:
        try:
            auth.set_password(env_user, env_pass)
            print(f"[初始化] 已从环境变量设置账号: {env_user}")
        except ValueError as exc:
            print(f"[初始化] 环境变量账号设置失败: {exc}")
    if not auth.is_configured():
        token = auth.get_setup_token()
        print(f"\n{'=' * 56}")
        print(f"[初始化] 首次使用，请在登录页输入以下令牌设置密码：")
        print(f"[初始化] {token}")
        print(f"[初始化] 也可读取文件 data/.setup_token")
        print(f"[初始化] 或在编排里配置 EH_USER / EH_PASSWORD 环境变量")
        print(f"{'=' * 56}\n")
    # 修复卡住的 uploading 状态：上次转存被中断（取消/重启）时可能残留
    try:
        fixed = 0
        for item in store.list_all(DATA_ROOT):
            if (item.get("onedrive") or {}).get("state") == "uploading":
                store.set_od_state(DATA_ROOT, item["gid"], "pending",
                                   error="上次转存被中断，已重置为待转存")
                fixed += 1
        if fixed:
            print(f"[启动] 已重置 {fixed} 个卡在上传中的画廊为待转存")
    except Exception as exc:
        print(f"[启动] 修复上传状态失败: {exc}")
    # 定期自动刷新 OneDrive token（守护线程，随进程退出）
    threading.Thread(target=token_refresh_loop, daemon=True).start()


def token_refresh_loop():
    """定期刷新 OneDrive token，保持 refresh_token 活跃（避免长期不用失效）"""
    interval = 6 * 3600  # 每 6 小时尝试一次
    while True:
        time.sleep(interval)
        try:
            data = onedrive.load_tokens()
            if not data:
                continue
            # 只剩 30 分钟有效期时才主动刷新，避免无谓请求
            if data.get("expires_at", 0) - time.time() > 1800:
                continue
            tok, err = onedrive.get_access_token()
            if err:
                print(f"[Token] 自动刷新失败: {err}")
            else:
                print("[Token] 已自动刷新 OneDrive 令牌")
        except Exception as exc:
            print(f"[Token] 自动刷新异常: {exc}")


def task_set(**kwargs):
    with TASK_LOCK:
        TASK.update(kwargs)


# 看门狗：最近一次进度推进的时间戳（track_set 更新百分比时自动刷新）
PROGRESS_TS = {"at": time.time()}


class SpeedMeter:
    """根据累计字节数计算实时速度（每 1 秒更新一次，避免抖动）"""
    def __init__(self):
        self.last_bytes = 0
        self.last_ts = time.time()
        self.speed = ""

    def update(self, bytes_done):
        now = time.time()
        dt = now - self.last_ts
        if dt >= 1.0 and bytes_done >= self.last_bytes:
            bps = (bytes_done - self.last_bytes) / dt
            if bps >= 1024 * 1024:
                self.speed = f"{bps / 1024 / 1024:.1f} MB/s"
            elif bps >= 1024:
                self.speed = f"{bps / 1024:.0f} KB/s"
            else:
                self.speed = f"{bps:.0f} B/s"
            self.last_bytes = bytes_done
            self.last_ts = now
        return self.speed


def track_set(track, **kwargs):
    """更新双轨状态中的一条（download / upload / single）"""
    with TASK_LOCK:
        t = TASK.setdefault("tracks", {}).setdefault(track, {})
        t.update(kwargs)
        if "percent" in kwargs or "stage" in kwargs:
            PROGRESS_TS["at"] = time.time()


def track_reset():
    with TASK_LOCK:
        TASK["tracks"] = {}
        TASK["method"] = ""


def task_snapshot():
    with TASK_LOCK:
        return dict(TASK)


def is_cancelled():
    with TASK_LOCK:
        return TASK.get("cancel_requested", False)


def request_cancel():
    with TASK_LOCK:
        if not TASK["running"]:
            return False
        TASK["cancel_requested"] = True
    # 把该任务标记的 uploading 重置为 pending，避免永久卡住
    try:
        fixed = 0
        for item in store.list_all(DATA_ROOT):
            if (item.get("onedrive") or {}).get("state") == "uploading":
                store.set_od_state(DATA_ROOT, item["gid"], "pending",
                                   error="任务已取消，重置为待转存")
                fixed += 1
        if fixed:
            print(f"[取消] 已重置 {fixed} 个上传中状态")
    except Exception:
        pass
    return True


def queue_snapshot():
    with QUEUE_LOCK:
        return [{"id": it["id"], "type": it["type"], "label": it["label"]}
                for it in TASK_QUEUE]


def _task_wrapper(target):
    """任务执行完/异常后，自动启动队列里的下一个"""
    try:
        target()
    except Exception as exc:
        task_set(running=False, error=str(exc), message=f"任务异常: {exc}")
    finally:
        with QUEUE_LOCK:
            nxt = TASK_QUEUE.pop(0) if TASK_QUEUE else None
        if nxt:
            _start_task_now(nxt["type"], nxt["target"], nxt["label"])


def _start_task_now(task_type, target, label=""):
    with TASK_LOCK:
        TASK.update({
            "running": True,
            "type": task_type,
            "label": label or task_type,
            "page": 0,
            "count": 0,
            "total": 0,
            "stage": "准备中",
            "percent": 0,
            "message": "准备中",
            "started_at": time.time(),
            "error": None,
            "cancel_requested": False,
            "queue_pos": 0,
        })
    threading.Thread(target=_task_wrapper, args=(target,), daemon=True).start()


def start_task(task_type, target, label=""):
    """任务入队：空闲立即执行，忙则排队。返回 (是否接受, 快照)"""
    with TASK_LOCK:
        busy = TASK["running"]
    if not busy:
        _start_task_now(task_type, target, label)
        return True, task_snapshot()
    with QUEUE_LOCK:
        QUEUE_SEQ["n"] += 1
        TASK_QUEUE.append({"id": QUEUE_SEQ["n"], "type": task_type,
                           "label": label or task_type, "target": target})
        pos = len(TASK_QUEUE)
    return True, {"queued": True, "position": pos, "type": task_type, "label": label or task_type}


def cancel_queued(task_id):
    with QUEUE_LOCK:
        for i, it in enumerate(TASK_QUEUE):
            if it["id"] == task_id:
                TASK_QUEUE.pop(i)
                return True
    return False


def clear_queue():
    with QUEUE_LOCK:
        n = len(TASK_QUEUE)
        TASK_QUEUE.clear()
    return n


def scheduler_loop():
    """定时同步守护线程：按配置间隔检查并触发

    注意：绝不能在持锁时 sleep，否则 /api/config 读 SCHED 会被阻塞几十秒。
    """
    while True:
        with SCHED_LOCK:
            enabled = SCHED["enabled"]
            interval = max(1, float(SCHED["interval_hours"])) * 3600
            now = time.time()
            last = SCHED["last_run"] or 0
        if not enabled:
            time.sleep(30)  # 锁外睡眠
            continue
        if now - last < interval:
            with SCHED_LOCK:
                SCHED["next_run"] = last + interval
            time.sleep(min(30, max(1, last + interval - now)))  # 锁外睡眠
            continue
        with TASK_LOCK:
            busy = TASK["running"]
        if not busy:
            print(f"[定时] 触发同步（间隔 {SCHED['interval_hours']} 小时）")
            with TASK_LOCK:
                SYNC_AUTO_FLAG["trigger"] = "scheduled"
            start_task("sync", run_sync, "抓取收藏夹")
            with SCHED_LOCK:
                SCHED["last_run"] = time.time()
                SCHED["next_run"] = time.time() + interval
        else:
            print("[定时] 任务仍在运行，本轮跳过")
            with SCHED_LOCK:
                SCHED["last_run"] = time.time()
        time.sleep(30)


def init_scheduler():
    cfg = load_cfg()
    sched = cfg.get("schedule") or {}
    with SCHED_LOCK:
        SCHED["enabled"] = bool(sched.get("enabled", False))
        SCHED["interval_hours"] = float(sched.get("interval_hours", 24))
        SCHED["last_run"] = sched.get("last_run")
        if SCHED["enabled"]:
            interval = max(1, SCHED["interval_hours"]) * 3600
            base = SCHED["last_run"] or time.time()
            SCHED["next_run"] = base + interval
        else:
            SCHED["next_run"] = None
    SCHED["thread"] = threading.Thread(target=scheduler_loop, daemon=True)
    SCHED["thread"].start()
    print(f"[启动] 定时同步: {'开启' if SCHED['enabled'] else '关闭'}，间隔 {SCHED['interval_hours']} 小时")


def run_sync():
    """后台线程：全量同步双站收藏（按 gid 去重，以里站优先）"""
    try:
        cfg = load_cfg()
        proxy = cfg.get("proxy", "")
        eh_client.install_proxy(proxy)
        opts = {
            "max_pages": int(cfg.get("max_pages", 0)),
            "delay": float(cfg.get("delay", 1.5)),
        }
        sites = probe_load_sites(cfg)
        if not sites:
            task_set(running=False, error="没有可用站点配置", message="没有可用站点配置")
            return

        # 里站优先：里站数据更全，同 gid 不会被表站覆盖
        sites.sort(key=lambda s: 0 if s["key"] == "ex" else 1)

        all_items, seen = [], set()
        for site in sites:
            if is_cancelled():
                task_set(running=False, message="已取消", stage="已取消", started_at=None)
                return
            cookie_str = eh_client.cookie_header(site["cookies"])
            def progress(page, count):
                task_set(page=page, count=count, message=f"{site['label']} 抓取第 {page + 1} 页")

            # 顺带解析收藏夹分类（含空分类），存到 data/_favcats.json
            try:
                fav_url = site["favorites"] + "?inline_set=dm_e"
                _, fhtml = probe.http_get(fav_url, cookie_str, site["host"])
                cats = probe.parse_favcats(fhtml)
                fc_path = DATA_ROOT / "_favcats.json"
                all_cats = {}
                if fc_path.exists():
                    try:
                        all_cats = json.loads(fc_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        all_cats = {}
                all_cats[site["key"]] = cats
                store.atomic_write_json(fc_path, all_cats)
                print(f"[同步] {site['label']} 分类 {len(cats)} 个")
            except Exception as exc:
                print(f"[同步] 分类解析失败（不影响画廊抓取）: {exc}")

            # 单站失败不中断整个同步：里站失败时表站继续（里站包含表站，
            # 但里站不可用时至少保住表站数据）
            try:
                items = eh_client.fetch_all_favorites(site, cookie_str, opts, progress=progress)
            except Exception as exc:
                print(f"[同步] {site['label']} 抓取失败，跳过该站：{exc}")
                task_set(message=f"{site['label']} 抓取失败，尝试其他站", stage="站点失败")
                continue
            for it in items:
                if it["gid"] not in seen:
                    it["site"] = site["key"]
                    all_items.append(it)
                    seen.add(it["gid"])
            task_set(message=f"{site['label']} 完成，累计 {len(all_items)} 个画廊", count=len(all_items))

        if not all_items:
            task_set(running=False, error="没有抓到任何画廊", message="没有抓到任何画廊")
            return

        # 批量补元数据（gdata）
        task_set(message=f"取元数据（共 {len(all_items)} 条）")
        ex_site = next((s for s in sites if s["key"] == "ex"), sites[0])
        ex_cookie = eh_client.cookie_header(ex_site["cookies"])
        metas = eh_client.fetch_metadata(all_items, ex_site, ex_cookie)

        # 入库 + 下载封面
        for idx, item in enumerate(all_items):
            gid = item["gid"]
            meta = metas.get(gid, {})
            store.ensure_gallery(DATA_ROOT, gid)
            store.save_meta(DATA_ROOT, gid, {
                "title": meta.get("title", ""),
                "title_jpn": meta.get("title_jpn", ""),
                "favcat": item.get("favcat", ""),
                "category": meta.get("category", ""),
                "filecount": meta.get("filecount", ""),
                "posted": meta.get("posted", ""),
                "rating": meta.get("rating", ""),
                "tags": meta.get("tags", []),
                "thumb": meta.get("thumb", ""),
                "source_site": item.get("site", ""),
                "token": item.get("token", ""),
            })
            old_state = store.get_state(DATA_ROOT, gid)
            if old_state not in ("done", "failed"):
                store.set_state(DATA_ROOT, gid, "pending")

            if meta.get("thumb") and not store.has_cover(DATA_ROOT, gid):
                eh_client.download_cover(
                    meta["thumb"],
                    store.cover_path(DATA_ROOT, gid),
                    ex_cookie,
                    ex_site["host"],
                )

            if idx % 10 == 0:
                task_set(count=idx + 1, message=f"入库 {idx + 1}/{len(all_items)}")

        trigger = SYNC_AUTO_FLAG["trigger"] or "manual"
        trigger_label = {"manual": "手动", "auto": "转存前自动", "scheduled": "定时"}.get(trigger, trigger)
        sync_history.add("sync", count=len(all_items),
                         gids=[i["gid"] for i in all_items],
                         detail=f"抓取收藏夹完成：{len(all_items)} 个画廊",
                         extra={"trigger": trigger, "trigger_label": trigger_label})
        SYNC_AUTO_FLAG["trigger"] = None
        task_set(
            running=False,
            count=len(all_items),
            total=len(all_items),
            stage="完成", percent=100,
            message=f"同步完成：{len(all_items)} 个画廊",
            started_at=None,
        )
    except Exception as exc:
        SYNC_AUTO_FLAG["trigger"] = None
        task_set(running=False, error=str(exc), message=f"同步失败: {exc}")


def probe_load_sites(cfg):
    """按 SITE_PRESETS 构造站点列表（沿用 probe 的校验规则）"""
    result = []
    raw = cfg.get("sites") or {}
    for key, overrides in raw.items():
        key = key.lower()
        if key not in eh_client.SITE_PRESETS:
            continue
        if not isinstance(overrides, dict) or overrides.get("enabled") is False:
            continue
        preset = eh_client.SITE_PRESETS[key]
        cookies = overrides.get("cookies") or cfg.get("cookies") or {}
        missing = [k for k in preset["required"] if not cookies.get(k)]
        if missing:
            continue
        result.append({
            "key": key,
            "label": preset["label"],
            "host": overrides.get("host", preset["host"]),
            "favorites": overrides.get("favorites", preset["favorites"]),
            "api": overrides.get("api", preset["api"]),
            "cookies": cookies,
        })
    return result


# ---------- OneDrive 转存 ----------

OD_STATE_LOCK = threading.Lock()
OD_STATES = {}  # OAuth state 防 CSRF，进程内短期保存
SYNC_AUTO_FLAG = {"trigger": None}  # 标记同步触发方式：manual/auto/scheduled/skip（模块级，跨线程可读）


def remote_year_folder(base, posted):
    """按画廊发布日期算年份子目录：base/YYYY。
    posted 是 Unix 时间戳（字符串或数字）；无效时返回 base（不分类）。"""
    try:
        ts = float(posted)
        if ts <= 0:
            return base
        import datetime
        year = datetime.datetime.fromtimestamp(ts).year
        if 1990 <= year <= 2100:
            return f"{base.rstrip('/')}/{year}"
    except (ValueError, TypeError, OSError, OverflowError):
        pass
    return base


def list_remote_files_recursive(base):
    """列出 base 根目录 + 其下年份子目录的所有文件（兼容旧的根目录文件）。
    返回文件列表，每项含 name/size/path。"""
    import datetime
    files = []
    seen_dirs = set()
    # 根目录（旧文件在根，没有年份分类）
    try:
        files.extend(onedrive.list_files(base).get("files", []))
        seen_dirs.add(base.strip("/"))
    except Exception:
        pass
    # 年份子目录：扫描 base 下的一级文件夹，只认 4 位年份名
    try:
        folders = onedrive.list_folders(base).get("folders", [])
        for f in folders:
            name = f.get("name", "")
            if re.fullmatch(r"(19|20)\d{2}", name):
                sub = f"{base.rstrip('/')}/{name}"
                if sub.strip("/") in seen_dirs:
                    continue
                seen_dirs.add(sub.strip("/"))
                try:
                    files.extend(onedrive.list_files(sub).get("files", []))
                except Exception:
                    pass
    except Exception:
        pass
    return files


def auto_verify_remote(gids, cfg):
    """转存前自动核对：扫描 OneDrive 已有文件（含年份子目录），匹配 gid 标为 done。
    返回 (已存在数量, 剩余待转存 gid 列表)
    """
    remote_folder = (cfg.get("onedrive") or {}).get("folder", "EH Archive")
    try:
        remote_files = list_remote_files_recursive(remote_folder)
    except Exception as exc:
        print(f"[转存前核对] 扫描失败（跳过，按原计划转存）: {exc}")
        return 0, list(gids)
    remote_gids = set()
    for rf in remote_files:
        m = re.match(r"^(\d+)_", rf["name"])
        if m:
            remote_gids.add(m.group(1))
    already, todo = [], []
    for gid in gids:
        if gid in remote_gids:
            meta = store.load_meta(DATA_ROOT, gid) or {}
            store.set_od_state(DATA_ROOT, gid, "done",
                               remote_path=next((rf["path"] for rf in remote_files
                                                 if rf["name"].startswith(gid + "_")), ""))
            already.append(gid)
        else:
            todo.append(gid)
    if already:
        print(f"[转存前核对] 发现 {len(already)} 个已在 OneDrive，跳过下载")
    return len(already), todo


def _pipeline_download(gid, meta, cfg, sites, site_map, method, dltype, total, idx, progress_state, io_guard=None):
    """流水线下载阶段：下载单本画廊 zip 到 pipeline 目录，返回 zip 路径"""
    archive = store.archive_path(DATA_ROOT, gid)
    site_key = meta.get("source_site", "e")
    site = site_map.get(site_key) or (sites[0] if sites else None)
    if not site:
        raise RuntimeError("没有可用的 EH 站点配置")
    cookie_str = eh_client.cookie_header(site["cookies"])
    quality = (cfg.get("onedrive") or {}).get("quality", "original")
    if quality not in ("original", "standard"):
        quality = "original"
    if not archive.exists():
        if method == "archive":
            task_set(message=f"{gid} 请求 EH 归档（消耗 GP）…", stage="请求归档")
            dl_url, _ = eh_client.archive_request(site, gid, meta.get("token", ""), cookie_str, dltype)
            arc_meter = SpeedMeter()
            def arc_progress(done, total_bytes):
                pct = int(done * 100 / total_bytes) if total_bytes else 0
                speed = arc_meter.update(done)
                track_set("download", stage="下载归档", percent=pct, speed=speed, bytes=done)
                task_set(message=f"{gid} 下载归档 {pct}%" + (f" · {speed}" if speed else ""), stage="下载归档",
                         percent=int(idx * 100 / total + pct / total) if total else pct)
            eh_client.download_archive_file(dl_url, archive, cookie_str, site["host"], progress=arc_progress)
        else:
            dl_meter = SpeedMeter()
            def dl_progress(done, allpages, bytes_done=0):
                pct = int(done * 100 / allpages) if allpages else 0
                speed = dl_meter.update(bytes_done) if bytes_done else ""
                track_set("download", stage="下载原图", percent=pct, speed=speed, bytes=bytes_done)
                task_set(message=f"{gid} 下载原图 {done}/{allpages}" + (f" · {speed}" if speed else ""), stage="下载原图",
                         percent=int(idx * 100 / total + pct / total) if total else pct)
            dl_delay = float(cfg.get("download_delay", 0.15))
            workers = int(cfg.get("download_workers", 2))
            def heartbeat():
                PROGRESS_TS["at"] = time.time()  # 单页开始/重试都打卡，避免慢页被误判卡死

            def list_progress(page_no, found):
                # 抓页数列表阶段：明确显示进度，不再让用户以为是下载卡住
                track_set("download", stage=f"抓取页数列表 {page_no} 页", percent=0)
                task_set(message=f"{gid} 抓取页数列表 {page_no} 页（已找到 {found} 张）",
                         stage="抓取页数列表", count=progress_state["n"], total=total)

            eh_client.download_gallery(site, gid, meta.get("token", ""), cookie_str,
                                       archive, quality=quality, progress=dl_progress,
                                       delay=dl_delay, cancel=is_cancelled, workers=workers,
                                       heartbeat=heartbeat, io_guard=io_guard,
                                       use_fadvise=bool(cfg.get("fadvise_enabled", False)),
                                       list_progress=list_progress,
                                       pages_cache_dir=str(DATA_ROOT / "_pages_cache"),
                                       concurrency=int(cfg.get("pages_fetch_concurrency", 3)),
                                       throttle=float(cfg.get("pages_fetch_throttle", 0.3)))
    return archive


def run_upload(gids, method="pages", dltype="res"):
    """转存主流程：下载与上传流水线并行，重叠利用 EH 与 OneDrive 两条链路。

    method: pages=逐页下载（免费） | archive=EH归档（消耗GP）
    流水线：下载线程顺序下载 → queue(缓冲1本) → 上传线程上传，
    总耗时 ≈ max(总下载, 总上传)，而非两者之和。
    """
    import queue
    try:
        cfg = load_cfg()
        track_reset()
        quality_now = (cfg.get("onedrive") or {}).get("quality", "original")
        if method == "archive":
            method_label = "归档原图（消耗GP）" if dltype == "org" else "归档1280x（消耗GP）"
        else:
            method_label = "逐页原图（免费）" if quality_now == "original" else "逐页标准画质（免费）"
        task_set(method=method_label)
        task_set(message="转存前核对 OneDrive…", stage="核对远端")
        _, gids = auto_verify_remote(gids, cfg)
        if not gids:
            task_set(running=False, message="全部已转存（核对后无需下载）", count=0,
                     stage="完成", percent=100, started_at=None)
            return
        od_cfg = cfg.get("onedrive") or {}
        remote_folder = od_cfg.get("folder", "EH Archive")
        quality = od_cfg.get("quality", "original")
        min_free_gb = float(cfg.get("min_free_gb", 5))
        sites = probe_load_sites(cfg)
        site_map = {s["key"]: s for s in sites}
        total = len(gids)
        pipeline_dir = DATA_ROOT / "_pipeline"
        pipeline_dir.mkdir(parents=True, exist_ok=True)
        serial_mode = bool(cfg.get("serial_mode", True))  # 串行模式：下载完等上传完再下一本
        work_q = queue.Queue(maxsize=1)   # 缓冲 1 本：下载领先上传最多 1 本
        dl_done = threading.Event()
        done_counter = {"n": 0}
        failed = []
        if serial_mode:
            print("[转存] 串行模式：下载完等上传完再下一本，避免IO竞争")

        # 全局 IO 背压：下载(写盘)与上传(读盘)共用同一实例，
        # 压力高时两边都暂停，避免"下载停了但上传还在猛读"导致 IO 继续冲高
        import io_guard as _io_guard
        io_guard = _io_guard.IOGuard(
            high=float(cfg.get("io_guard_high", 55)),
            low=float(cfg.get("io_guard_low", 20)),
            enabled=bool(cfg.get("io_guard_enabled", True)),
            on_pause=lambda: PROGRESS_TS.__setitem__("at", time.time()),
            on_event=lambda paused, psi: track_set(
                "download", stage="等待IO缓解" if paused else "下载原图"),
        )

        def downloader():
            try:
                for idx, gid in enumerate(gids):
                    if is_cancelled():
                        break
                    du = store.disk_usage(DATA_ROOT)
                    if du.get("free_gb") is not None and du["free_gb"] < min_free_gb:
                        raise RuntimeError(f"磁盘剩余 {du['free_gb']}GB < {min_free_gb}GB")
                    meta = store.load_meta(DATA_ROOT, gid) or {}
                    if (meta.get("onedrive") or {}).get("state") == "done":
                        done_counter["n"] += 1
                        continue
                    try:
                        store.set_od_state(DATA_ROOT, gid, "uploading")
                        dl_title = (meta.get("title") or meta.get("title_jpn") or f"gid {gid}")[:80]
                        track_set("download", gid=gid, title=dl_title, stage="下载中", percent=0,
                                  index=idx + 1, total=total)
                        task_set(message=f"下载 {gid}（{idx + 1}/{total}）", count=done_counter["n"],
                                 total=total, stage="下载中")
                        path = _pipeline_download(gid, meta, cfg, sites, site_map,
                                                  method, dltype, total, idx, done_counter,
                                                  io_guard=io_guard)
                        track_set("download", stage="已下载", percent=100)
                        try:
                            work_q.put((gid, path), timeout=3)
                        except queue.Full:
                            if is_cancelled():
                                break
                            work_q.put((gid, path))  # 上传线程还在，正常等待
                        if serial_mode:
                            # 串行：等队列里这一本被上传线程取走并处理完（task_done）
                            # 用 queue.join() 而非 Event，避免初始set/clear时序竞态
                            work_q.join()
                            if is_cancelled():
                                break
                    except InterruptedError:
                        break
                    except eh_client.GalleryGone as exc:
                        # 画廊已从 EH 删除：标 gone（永久状态），不算普通失败
                        store.set_od_state(DATA_ROOT, gid, "gone", error=str(exc))
                        print(f"[转存] {gid} 已从 EH 删除，标记 gone")
                    except Exception as exc:
                        store.set_od_state(DATA_ROOT, gid, "failed", error=f"下载失败: {exc}")
                        failed.append(f"{gid}: {exc}")
            finally:
                dl_done.set()

        def uploader():
            while True:
                try:
                    item = work_q.get(timeout=0.3)
                except queue.Empty:
                    if dl_done.is_set():
                        break
                    continue
                gid, path = item
                try:
                    if is_cancelled():
                        break
                    meta = store.load_meta(DATA_ROOT, gid) or {}
                    up_title = (meta.get("title") or meta.get("title_jpn") or f"gid {gid}")[:80]
                    track_set("upload", gid=gid, title=up_title, stage="上传中", percent=0,
                              index=done_counter["n"] + 1, total=total)
                    filename = onedrive.safe_filename(f"{gid}_{meta.get('title', 'gallery')[:80]}") + ".zip"
                    up_meter = SpeedMeter()
                    def up_progress(done, allbytes):
                        pct = int(done * 100 / allbytes) if allbytes else 0
                        speed = up_meter.update(done)
                        track_set("upload", stage="上传 OneDrive", percent=pct, speed=speed, bytes=done)
                        task_set(message=f"上传 {gid} {pct}%" + (f" · {speed}" if speed else ""), stage="上传 OneDrive",
                                 count=done_counter["n"], total=total,
                                 percent=int((done_counter["n"] * 100 + pct) / total) if total else pct)
                    task_set(message=f"上传 {gid}", stage="上传 OneDrive",
                             count=done_counter["n"], total=total)
                    # 按年份分文件夹：base/YYYY/filename（旧文件仍在 base 根，兼容）
                    year_folder = remote_year_folder(remote_folder, meta.get("posted"))
                    onedrive.upload_file(str(path), year_folder, filename, progress=up_progress,
                                         io_guard=io_guard)
                    path.unlink(missing_ok=True)
                    store.set_od_state(DATA_ROOT, gid, "done", remote_path=f"{year_folder}/{filename}")
                    track_set("upload", stage="已完成", percent=100)
                    done_counter["n"] += 1
                except Exception as exc:
                    store.set_od_state(DATA_ROOT, gid, "failed", error=f"上传失败: {exc}")
                    failed.append(f"{gid}: {exc}")
                    path.unlink(missing_ok=True)
                finally:
                    # 必须 task_done，否则下载线程的 work_q.join() 永久阻塞
                    work_q.task_done()

        import threading as _threading
        # 看门狗：进度超过阈值无推进 → 自动中断，避免大画廊卡死永久挂起
        stall_limit = max(60, float(cfg.get("stall_timeout_sec", 600)))
        PROGRESS_TS["at"] = time.time()
        watchdog = {"fired": False}
        t_dl = _threading.Thread(target=downloader, daemon=True)
        t_up = _threading.Thread(target=uploader, daemon=True)
        t_dl.start(); t_up.start()
        while t_dl.is_alive() or t_up.is_alive():
            t_dl.join(timeout=0.5); t_up.join(timeout=0.5)
            if not watchdog["fired"] and time.time() - PROGRESS_TS["at"] > stall_limit:
                watchdog["fired"] = True
                print(f"[看门狗] 进度 {stall_limit}s 无推进，自动中断任务")
                with TASK_LOCK:
                    TASK["cancel_requested"] = True
                    TASK["error"] = f"任务疑似卡死（{int(stall_limit)}秒无进展），已自动中断"
                store.set_od_state(DATA_ROOT, gids[done_counter["n"]] if done_counter["n"] < len(gids) else gids[-1],
                                   "failed", error=TASK["error"])
        # 清理流水线残留 zip（取消或异常时）
        for leftover in pipeline_dir.glob("*.zip"):
            if is_cancelled():
                leftover.unlink(missing_ok=True)
        ok = done_counter["n"]
        if watchdog["fired"]:
            task_set(running=False, message=f"已中断：疑似卡死（完成 {ok}/{total}）",
                     count=ok, stage="卡死中断", started_at=None)
            return
        if is_cancelled():
            task_set(running=False, message=f"已取消（完成 {ok}/{total}）", count=ok,
                     stage="已取消", started_at=None)
            return
        detail = f"转存到 OneDrive 完成：{ok}/{total} 个画廊（流水线）"
        if failed:
            # 失败原因直接写进 detail，历史记录里可见（extra 前端不显示）
            detail += "；失败：" + " | ".join(failed[:5])
            if len(failed) > 5:
                detail += f" 等{len(failed)}个"
        sync_history.add("upload", count=ok, gids=gids, detail=detail,
                         extra={"quality": quality, "folder": remote_folder,
                                "failed": failed[:10]})
        msg = f"转存完成：{ok}/{total} 个画廊"
        if failed:
            msg += f"，{len(failed)} 个失败"
        task_set(running=False, message=msg, count=ok, total=total,
                 stage="完成", percent=100, started_at=None)
    except Exception as exc:
        task_set(running=False, error=str(exc), message=f"转存失败: {exc}")


def needs_fresh_sync(cfg):
    """判断是否需要先抓取收藏夹：本地无数据 或 上次抓取超过 N 小时"""
    items = store.list_all(DATA_ROOT)
    if not items:
        return True, "本地没有收藏数据"
    latest_sync = sync_history.latest("sync")
    if not latest_sync:
        return True, "没有同步历史"
    max_age_h = float(cfg.get("sync_max_age_hours", 24))
    age_h = (time.time() - latest_sync["at"]) / 3600
    if age_h > max_age_h:
        return True, f"上次抓取在 {age_h:.1f} 小时前（阈值 {max_age_h}h）"
    return False, ""


def run_upload_with_sync(gids, method='pages', dltype='res'):
    """转存前先检查并自动抓取收藏夹，然后转存（共用同一任务状态）"""
    cfg = load_cfg()
    need, reason = needs_fresh_sync(cfg)
    if need:
        task_set(message=f"转存前自动抓取收藏夹：{reason}", stage="自动抓取收藏夹")
        with TASK_LOCK:
            SYNC_AUTO_FLAG["trigger"] = "auto"
        # 直接调用 run_sync 的核心逻辑（它会更新 TASK 并在完成时设 running=False）
        # 为避免它重置任务，我们用一个临时快照恢复
        run_sync()
        # run_sync 会把 running 设 False，这里恢复以便继续转存
        with TASK_LOCK:
            TASK["running"] = True
            TASK["started_at"] = time.time()
        # 重新读取需要转存的 gid（新抓取的收藏可能有新画廊）
        if not gids:
            gids = [i["gid"] for i in store.list_all(DATA_ROOT)
                    if (i.get("onedrive") or {}).get("state") not in ("done", "gone")]
    else:
        sync_history.add("sync", count=len(store.list_all(DATA_ROOT)),
                         detail="转存前检查：收藏夹数据新鲜，跳过抓取",
                         extra={"trigger": "skip", "trigger_label": "跳过"})
    run_upload(gids, method=method, dltype=dltype)


def _gids_label(gids, action="转存"):
    """生成带具体内容的任务标签：转存 3 个（4002179 标题…、4103877…）"""
    if not gids:
        return f"{action} 0 个"
    sample = []
    for gid in gids[:2]:
        meta = store.load_meta(DATA_ROOT, gid) or {}
        title = (meta.get("title") or meta.get("title_jpn") or "").strip()
        title = title[:18] + ("…" if len(title) > 18 else "")
        sample.append(f"{gid} {title}".strip())
    suffix = f" 等{len(gids)}个" if len(gids) > 2 else ""
    return f"{action} {len(gids)} 个（" + "、".join(sample) + suffix + "）"


def start_upload(gids, method='pages', dltype='res'):
    label = _gids_label(gids, '转存' if method == 'pages' else '归档转存')
    return start_task('upload', lambda: run_upload_with_sync(gids, method, dltype), label)


def run_download_local(gid):
    """从 OneDrive 下载 zip 到本地，供浏览器取用"""
    try:
        meta = store.load_meta(DATA_ROOT, gid) or {}
        remote = (meta.get("onedrive") or {}).get("remote_path", "")
        if not remote:
            raise RuntimeError("没有远端路径")
        archive = store.archive_path(DATA_ROOT, gid)

        def progress(done, total):
            pct = int(done * 100 / total) if total else 0
            task_set(message=f"下载 {gid} 到本地 {pct}%", count=pct)

        onedrive.download_file(remote, archive, progress=progress)
        sync_history.add("download", count=1, gids=[gid], detail=f"从 OneDrive 下载到本地：{gid}")
        task_set(running=False, message=f"已下载到本地：{gid}", count=100, started_at=None)
    except Exception as exc:
        task_set(running=False, error=str(exc), message=f"下载失败: {exc}")


def run_download_batch(gids):
    """批量从 OneDrive 下载 zip 到本地"""
    total = len(gids)
    ok_count = 0
    try:
        for idx, gid in enumerate(gids):
            if is_cancelled():
                task_set(running=False, message=f"已取消（完成 {idx}/{total}）", stage="已取消", started_at=None)
                return
            meta = store.load_meta(DATA_ROOT, gid) or {}
            remote = (meta.get("onedrive") or {}).get("remote_path", "")
            if not remote:
                continue
            task_set(message=f"下载 {gid}（{idx+1}/{total}）", count=idx+1, total=total,
                     stage="下载到本地", percent=int(idx*100/total))
            try:
                onedrive.download_file(remote, store.archive_path(DATA_ROOT, gid))
                ok_count += 1
            except Exception as exc:
                print(f"[批量下载] {gid} 失败: {exc}")
        sync_history.add("download", count=ok_count, gids=gids,
                         detail=f"批量下载到本地：{ok_count}/{total} 个")
        task_set(running=False, message=f"批量下载完成：{ok_count}/{total}", count=total,
                 total=total, stage="完成", percent=100, started_at=None)
    except Exception as exc:
        task_set(running=False, error=str(exc), message=f"批量下载失败: {exc}")


def remove_eh_favorite(gid, meta, cfg):
    """从 EH 网站真正取消收藏（不只是删本地）。
    返回 (成功?, 说明)。EH 失败时不应删本地，否则同步后收藏又回来。"""
    token = meta.get("token") or ""
    site_key = meta.get("source_site", "e")
    if not token:
        return False, "缺少画廊 token，无法取消 EH 收藏"
    sites = probe_load_sites(cfg)
    site_map = {s["key"]: s for s in sites}
    site = site_map.get(site_key) or (sites[0] if sites else None)
    if not site:
        return False, "没有可用的 EH 站点配置"
    eh_client.install_proxy(cfg.get("proxy", ""))
    cookie_str = eh_client.cookie_header(site["cookies"])
    ok, detail = eh_client.probe.unfavorite(site, gid, token, cookie_str)
    return ok, detail


def run_delete_batch(gids, delete_remote):
    """批量取消收藏：从EH取消收藏 + 删本地数据 + 可选删 OneDrive 文件"""
    cfg = load_cfg()
    total = len(gids)
    ok_count = 0
    failed = []
    for idx, gid in enumerate(gids):
        if is_cancelled():
            task_set(running=False, message=f"已取消（完成 {idx}/{total}）", stage="已取消", started_at=None)
            return
        task_set(message=f"取消收藏 {gid}（{idx+1}/{total}）", count=idx+1, total=total,
                 stage="取消收藏", percent=int(idx*100/total))
        meta = store.load_meta(DATA_ROOT, gid) or {}
        # 先真正取消 EH 网站收藏；失败则保留本地（否则同步后又回来）
        eh_ok, eh_detail = remove_eh_favorite(gid, meta, cfg)
        if not eh_ok:
            print(f"[批量删除] {gid} EH 取消收藏失败：{eh_detail}，保留本地")
            failed.append(f"{gid}: EH取消失败({eh_detail})")
            continue
        od = meta.get("onedrive") or {}
        if delete_remote and od.get("state") == "done" and od.get("remote_path"):
            try:
                onedrive.delete_remote(od["remote_path"])
            except Exception as exc:
                print(f"[批量删除] {gid} 云端删除失败: {exc}")
                failed.append(f"{gid}: 云端删除失败({exc})")
                continue  # 云端没删成，保留本地
        store.delete_gallery(DATA_ROOT, gid)
        import shutil
        shutil.rmtree(DATA_ROOT / "_cache" / gid, ignore_errors=True)
        ok_count += 1
    sync_history.add("delete", count=ok_count, gids=gids,
                     detail=f"批量取消收藏：{ok_count}/{total} 个" +
                            (f"（失败：{'; '.join(failed[:5])}）" if failed else ""))
    msg = f"批量取消收藏完成：{ok_count}/{total}"
    if failed:
        msg += f" · {len(failed)} 个失败（EH取消失败会保留本地）"
    task_set(running=False, message=msg, count=total,
             total=total, stage="完成", percent=100, started_at=None)


def run_verify():
    """核对远端（双向）：
    1) 本地标 done 的 → 检查 OneDrive 上是否真在
    2) OneDrive 上有的 → 反向对齐本地未标 done 的（如手动上传过的）
    """
    try:
        cfg = load_cfg()
        remote_folder = (cfg.get("onedrive") or {}).get("folder", "EH Archive")
        # ---- 反向对齐：扫描远端文件，按文件名里的 gid 匹配本地 ----
        aligned, scanned = 0, 0
        try:
            remote_files = list_remote_files_recursive(remote_folder)
            scanned = len(remote_files)
            local_items = {i["gid"]: i for i in store.list_all(DATA_ROOT)}
            for rf in remote_files:
                m = re.match(r"^(\d+)_", rf["name"])
                if not m:
                    continue
                gid = m.group(1)
                if gid not in local_items:
                    continue  # 远端有但本地无记录，跳过（不凭空建数据）
                cur = (local_items[gid].get("onedrive") or {}).get("state")
                if cur == "done":
                    continue
                store.set_od_state(DATA_ROOT, gid, "done", remote_path=rf["path"])
                aligned += 1
            if aligned:
                print(f"[核对] 反向对齐 {aligned} 个（远端已存在但本地未标记）")
        except Exception as exc:
            print(f"[核对] 远端扫描失败（跳过反向对齐）: {exc}")

        items = [i for i in store.list_all(DATA_ROOT)
                 if (i.get("onedrive") or {}).get("state") == "done"]
        checked, missing, ok = 0, 0, 0
        for idx, item in enumerate(items):
            if is_cancelled():
                task_set(running=False, message=f"已取消（核对 {idx}/{len(items)}）", stage="已取消", started_at=None)
                return
            gid = item["gid"]
            remote = (item.get("onedrive") or {}).get("remote_path", "")
            task_set(message=f"核对 {gid}（{idx + 1}/{len(items)}）", count=idx + 1)
            try:
                info = onedrive.file_info(remote) if remote else None
            except Exception:
                info = None  # 查询失败按异常处理，不直接判丢失
            checked += 1
            if info is None:
                missing += 1
                store.set_od_state(DATA_ROOT, gid, "missing", remote_path=remote,
                                   error="OneDrive 上未找到文件（可能手动删除或上传未完成）")
            else:
                ok += 1
                # 文件在，确保状态是 done（清除历史错误）
                cur = (store.load_meta(DATA_ROOT, gid) or {}).get("onedrive", {})
                if cur.get("state") != "done" or cur.get("error"):
                    store.set_od_state(DATA_ROOT, gid, "done", remote_path=remote)
            if idx % 5 == 0:
                time.sleep(0.2)
        sync_history.add("verify", count=checked, gids=[i["gid"] for i in items],
                         detail=f"核对远端：{ok} 正常 / {missing} 缺失 / {aligned} 个已对齐",
                         extra={"ok": ok, "missing": missing, "aligned": aligned, "scanned": scanned})
        msg = f"核对完成：{ok} 个正常，{missing} 个缺失（共 {checked}）"
        if aligned:
            msg += f"，新对齐 {aligned} 个远端已有文件"
        task_set(running=False, message=msg, count=checked, started_at=None)
    except Exception as exc:
        task_set(running=False, error=str(exc), message=f"核对失败: {exc}")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        line = fmt % args
        # 避免在日志里留下 OAuth 授权码/令牌
        if "/api/onedrive/callback" in line or "code=" in line:
            line = re.sub(r"(code|state|code_verifier)=[^&\s]+", r"\1=***", line)
        if "/api/auth/" in line:
            line = re.sub(r"(password|setup_token)=[^&\s]+", r"\1=***", line)
        print(f"[HTTP] {self.address_string()} - {line}")

    def _send(self, status, body, content_type="application/json; charset=utf-8", cache_control=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control or "no-store")
        if cache_control:
            self.send_header("ETag", f'"{hash(body):x}"')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass  # 客户端提前断开（如前端超时），忽略即可

    def _json_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def _session_token(self):
        cookies = self.headers.get("Cookie", "")
        for part in cookies.split(";"):
            k, _, v = part.strip().partition("=")
            if k == auth.COOKIE_NAME:
                return v
        return ""

    def _require_auth(self):
        """未登录返回 False 并已发出 401"""
        if auth.valid_session(self._session_token()):
            return True
        self._send(401, {"error": "未登录", "needs_auth": True})
        return False

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        # 浏览器访问页面根路径时，未登录应跳转登录页而不是返回 JSON
        if path in ("/", "/index.html") and auth.is_configured():
            if not auth.valid_session(self._session_token()):
                return self._redirect("/static/login.html")

        if not auth.is_configured():
            if path in ("/", "/index.html", "/static/login.html"):
                return self._redirect("/static/login.html")
            self._send(503, {"error": "请先初始化登录密码", "needs_setup": True})
            return
        if path in ("/api/auth/status", "/static/login.html", "/static/cookie-helper.html", "/static/style.css", "/api/onedrive/callback"):
            pass  # 登录相关与回调免鉴权
        elif path.startswith("/static/"):
            if not self._require_auth():
                return
        elif not self._require_auth():
            return

        if path == "/api/auth/status":
            return self._send(200, {
                "logged_in": auth.valid_session(self._session_token()),
                "configured": True,
                "username": auth.get_username(),
                "version": app_version(),
            })

        if path == "/api/config":
            cfg = load_cfg()
            with SCHED_LOCK:
                sched_info = {
                    "enabled": SCHED["enabled"],
                    "interval_hours": SCHED["interval_hours"],
                    "last_run": SCHED["last_run"],
                    "next_run": SCHED["next_run"],
                }
            od_cfg = cfg.get("onedrive") or {}
            _, default_client, _, default_folder = onedrive.get_config(cfg)
            safe = {
                "proxy": mask_proxy(cfg.get("proxy", "")),
                "max_pages": cfg.get("max_pages", 0),
                "delay": cfg.get("delay", 1.5),
                "download_delay": cfg.get("download_delay", 0.15),
                "download_workers": cfg.get("download_workers", 2),
                "stall_timeout_sec": cfg.get("stall_timeout_sec", 600),
                "serial_mode": cfg.get("serial_mode", True),
                "max_pages_filter": cfg.get("max_pages_filter", 500),
                "pages_fetch_concurrency": cfg.get("pages_fetch_concurrency", 3),
                "pages_fetch_throttle": cfg.get("pages_fetch_throttle", 0.3),
                "fadvise_enabled": cfg.get("fadvise_enabled", False),
                "io_guard_enabled": cfg.get("io_guard_enabled", True),
                "io_guard_high": cfg.get("io_guard_high", 55),
                "io_guard_low": cfg.get("io_guard_low", 20),
                "min_free_gb": cfg.get("min_free_gb", 5),
                "schedule": sched_info,
                "onedrive": {
                    "provider": od_cfg.get("provider", "global"),
                    "client_id": od_cfg.get("client_id", default_client),
                    "using_public_client": (
                        not od_cfg.get("client_id")
                        or od_cfg.get("client_id") == onedrive.RCLONE_CLIENT_ID
                    ),
                    "folder": od_cfg.get("folder", default_folder),
                    "quality": od_cfg.get("quality", "original"),
                    "redirect_uri": od_cfg.get("redirect_uri", ""),
                },
                "sites": {
                    key: {
                        "configured": all(
                            (data.get("cookies", {}).get(k))
                            for k in eh_client.SITE_PRESETS.get(key, {}).get("required", ())
                        ),
                        "cookies": {
                            k: mask(v)
                            for k, v in (data.get("cookies", {}) or {}).items()
                        },
                    }
                    for key, data in (cfg.get("sites") or {}).items()
                },
            }
            return self._send(200, safe)

        if path == "/api/favcats":
            fc_path = DATA_ROOT / "_favcats.json"
            cats = {}
            if fc_path.exists():
                try:
                    cats = json.loads(fc_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    cats = {}
            # 合并双站分类（按 index+name 去重），附每站的分类名
            merged = {}
            for site_key, items in cats.items():
                for c in items:
                    idx = c["index"]
                    if idx not in merged:
                        merged[idx] = {"index": idx, "name": c["name"], "count": 0, "sites": {}}
                    merged[idx]["count"] += c.get("count", 0)
                    merged[idx]["sites"][site_key] = c["name"]
            return self._send(200, {"categories": sorted(merged.values(), key=lambda x: x["index"]),
                                    "by_site": cats})

        if path == "/api/galleries":
            return self._send(200, store.list_all(DATA_ROOT))

        if path == "/api/stats":
            result = store.stats(DATA_ROOT)
            result["disk"] = store.disk_usage(DATA_ROOT)
            result["local_archives_size"] = store.local_archives_size(DATA_ROOT)
            latest_sync = sync_history.latest("sync")
            latest_upload = sync_history.latest("upload")
            result["last_sync"] = (
                {"at": latest_sync["at"], "time": sync_history.format_time(latest_sync["at"]),
                 "count": latest_sync.get("count", 0), "detail": latest_sync.get("detail", ""),
                 "trigger": latest_sync.get("trigger", ""),
                 "trigger_label": latest_sync.get("trigger_label") or {
                     "manual": "手动", "auto": "转存前自动",
                     "scheduled": "定时", "skip": "跳过",
                 }.get(latest_sync.get("trigger", ""), "")}
                if latest_sync else None
            )
            with SCHED_LOCK:
                next_run = SCHED["next_run"]
                sched_enabled = SCHED["enabled"]
                interval_h = SCHED["interval_hours"]
            result["scheduler"] = {
                "enabled": sched_enabled,
                "interval_hours": interval_h,
                "next_run": next_run,
                "next_run_str": sync_history.format_time(next_run) if next_run else "",
            }
            result["last_upload"] = (
                {"at": latest_upload["at"], "time": sync_history.format_time(latest_upload["at"]),
                 "count": latest_upload.get("count", 0), "detail": latest_upload.get("detail", "")}
                if latest_upload else None
            )
            return self._send(200, result)

        if path == "/api/history":
            records = sync_history.list_all()
            for r in records:
                r["time_str"] = sync_history.format_time(r["at"])
                if not r.get("trigger_label") and r.get("trigger"):
                    r["trigger_label"] = {
                        "manual": "手动", "auto": "转存前自动",
                        "scheduled": "定时", "skip": "跳过",
                    }.get(r["trigger"], r["trigger"])
            return self._send(200, records)

        if path.startswith("/api/archive/info/"):
            gid = path.split("/")[-1]
            if not gid.isdigit():
                return self._send(400, {"error": "非法 gid"})
            meta = store.load_meta(DATA_ROOT, gid)
            if not meta:
                return self._send(404, {"error": "画廊不存在"})
            cfg = load_cfg()
            eh_client.install_proxy(cfg.get("proxy", ""))
            site_key = meta.get("source_site", "e")
            sc = (cfg.get("sites") or {}).get(site_key) or {}
            site = dict(eh_client.SITE_PRESETS.get(site_key, eh_client.SITE_PRESETS["e"]))
            site["key"] = site_key
            site["cookies"] = sc.get("cookies") or {}
            try:
                info = eh_client.archive_info(site, gid, meta.get("token", ""),
                                              eh_client.cookie_header(sc.get("cookies") or {}))
                return self._send(200, info)
            except Exception as exc:
                return self._send(502, {"error": f"查询归档信息失败: {exc}"})

        if path == "/api/task":
            snap = task_snapshot()
            snap["queue"] = queue_snapshot()
            return self._send(200, snap)

        if path == "/api/diagnostics":
            return self._send(200, diagnostics.run_all(load_cfg()))

        if path == "/api/eh/account":
            site_key = query.get("site", ["e"])[0]
            if site_key not in ("e", "ex"):
                site_key = "e"
            try:
                if query.get("force"):
                    eh_account.invalidate_cache(site_key)
                return self._send(200, eh_account.get_account_info(load_cfg(), site_key))
            except Exception as exc:
                return self._send(500, {"error": str(exc)[:200]})

        if path.startswith("/api/cover/"):
            gid = path.split("/")[-1]
            if not gid.isdigit():
                return self._send(400, {"error": "非法 gid"})
            cover = store.cover_path(DATA_ROOT, gid)
            if not cover.exists():
                return self._send(404, {"error": "封面不存在"})
            ctype = mimetypes.guess_type(str(cover))[0] or "image/webp"
            # 封面是静态文件：让浏览器缓存7天，避免滚动/重渲染时反复请求读盘
            return self._send(200, cover.read_bytes(), ctype,
                              cache_control="public, max-age=604800")

        if path.startswith("/api/view/"):
            """在线观看：代理 EH 图片页，带本地缓存（看过的不重复消耗额度）"""
            parts = path.strip("/").split("/")
            if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
                return self._send(400, {"error": "非法图片请求"})
            gid, page = parts[2], int(parts[3])
            meta = store.load_meta(DATA_ROOT, gid)
            if not meta:
                return self._send(404, {"error": "画廊不存在"})
            cache_dir = DATA_ROOT / "_cache" / gid
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file = cache_dir / str(page)
            if cache_file.exists():
                cached = cache_file.read_bytes()
                if cached[:4] == b"RIFF" and cached[8:12] == b"WEBP":
                    ctype = "image/webp"
                elif cached[:8] == b"\x89PNG\r\n\x1a\n":
                    ctype = "image/png"
                else:
                    ctype = "image/jpeg"
                return self._send(200, cached, ctype)
            try:
                cfg = load_cfg()
                eh_client.install_proxy(cfg.get("proxy", ""))
                site_key = meta.get("source_site", "e")
                site_cfg = (cfg.get("sites") or {}).get(site_key) or {}
                cookies = site_cfg.get("cookies") or {}
                site = dict(eh_client.SITE_PRESETS.get(site_key, eh_client.SITE_PRESETS["e"]))
                site["key"] = site_key
                site["cookies"] = cookies
                quality = (cfg.get("onedrive") or {}).get("quality", "standard")
                if quality not in ("original", "standard"):
                    quality = "standard"
                data, ctype = eh_client.fetch_page_image(
                    site, gid, meta.get("token", ""), page,
                    eh_client.cookie_header(cookies), quality=quality,
                )
                cache_file.write_bytes(data)
                return self._send(200, data, ctype)
            except Exception as exc:
                return self._send(502, {"error": f"取图失败: {exc}"})

        if path.startswith("/api/archive/"):
            gid = path.split("/")[-1]
            if not gid.isdigit():
                return self._send(400, {"error": "非法 gid"})
            archive = store.archive_path(DATA_ROOT, gid)
            if not archive.exists():
                return self._send(404, {"error": "本地 zip 不存在，请先点「下载到本地」"})
            meta = store.load_meta(DATA_ROOT, gid) or {}
            filename = onedrive.safe_filename(f"{gid}_{meta.get('title', 'gallery')[:80]}") + ".zip"
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(archive.stat().st_size))
            self.end_headers()
            with open(archive, "rb") as f:
                while True:
                    chunk = f.read(256 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        if path == "/api/onedrive/auth":
            cfg = load_cfg()
            od_cfg = cfg.get("onedrive") or {}
            provider, client_id, client_secret, folder = onedrive.get_config(cfg)
            # 用内置公共 client 时，回调必须是它注册的 http://localhost:53682/
            # 自定义 Azure 应用时可用配置里的 redirect_uri
            using_public = (
                not od_cfg.get("client_id")
                or od_cfg.get("client_id") == onedrive.RCLONE_CLIENT_ID
            )
            host_header = self.headers.get("Host", "")
            host = host_header.split(":")[0].lower()
            is_local = host in ("localhost", "127.0.0.1", "::1", "")
            # 域名访问 + 公共凭据：回调 http://localhost:53682/ 会跳到用户自己的设备，
            # 无法自动回到服务器。改用「手动粘贴授权码」模式：浏览器停在 localhost
            # 页面（连不上也没关系），用户把地址栏整段 URL 粘回本页即可换取令牌。
            # 这样个人账号无需注册 Azure 应用，也不用创建 Entra 租户。
            manual = using_public and not is_local
            if using_public:
                redirect_uri = "http://localhost:53682/"
            else:
                # 自定义应用：优先配置里的；没填则按当前访问域名自动生成
                redirect_uri = od_cfg.get("redirect_uri") or (
                    f"https://{host_header}/api/onedrive/callback"
                    if not is_local else "http://localhost:8765/api/onedrive/callback"
                )
            state = secrets.token_urlsafe(16)
            octx = {
                "state": state, "time": time.time(), "provider": provider,
                "client_id": client_id, "client_secret": client_secret,
                "redirect_uri": redirect_uri,
            }
            OD_STATES[state] = octx
            if using_public and not manual:
                ok, msg = oauth_callback.start(octx)
                if not ok:
                    OD_STATES.pop(state, None)
                    return self._send(500, {"error": msg})
            url = onedrive.auth_url(client_id, redirect_uri, state, provider)
            return self._send(200, {
                "url": url, "state": state, "provider": provider,
                "manual": manual, "redirect_uri": redirect_uri,
            })

        if path == "/api/onedrive/callback":
            code = query.get("code", [""])[0]
            state = query.get("state", [""])[0]
            if not code:
                err = query.get("error_description", ["授权失败"])[0]
                return self._send(400, f"授权失败：{err}")
            if state not in OD_STATES:
                return self._send(400, "state 校验失败，请重新授权")
            octx = OD_STATES.pop(state)
            if time.time() - octx["time"] > 600:
                return self._send(400, "授权请求已过期，请重新发起")
            try:
                tokens = onedrive.exchange_code(
                    code, octx["client_id"], octx["client_secret"],
                    octx["redirect_uri"], octx["provider"],
                )
                if "access_token" not in tokens:
                    raise RuntimeError(tokens.get("error_description", tokens.get("error", "未知错误")))
                onedrive.save_tokens(tokens, octx["client_id"], octx["client_secret"], octx["provider"])
            except Exception as exc:
                return self._send(500, f"换取令牌失败：{exc}")
            return self._send(200, """<!DOCTYPE html><html><head><meta charset="utf-8"><title>授权成功</title></head>
<body style="font-family:sans-serif;text-align:center;padding:60px;background:#0c0e13;color:#eef0f5">
<h1 style="color:#5ddba0">OneDrive 授权成功</h1><p>可以关闭此窗口，回到归档页面。</p>
<script>setTimeout(()=>window.close(),2000)</script></body></html>""", "text/html; charset=utf-8")

        if path == "/api/onedrive/status":
            return self._send(200, onedrive.status())

        if path == "/api/onedrive/token/export":
            """导出 token JSON（本机授权后复制到服务器用）"""
            data = onedrive.load_tokens()
            if not data:
                return self._send(404, {"error": "尚未授权 OneDrive，没有可导出的 token"})
            return self._send(200, data)

        if path == "/api/onedrive/mode":
            """检测当前访问模式：本机 vs 域名；公共凭据 vs 自定义"""
            cfg = load_cfg()
            od_cfg = cfg.get("onedrive") or {}
            using_public = (
                not od_cfg.get("client_id")
                or od_cfg.get("client_id") == onedrive.RCLONE_CLIENT_ID
            )
            host_header = self.headers.get("Host", "")
            host = host_header.split(":")[0].lower()
            is_local = host in ("localhost", "127.0.0.1", "::1", "")
            public_callback = f"{'https' if not is_local else 'http'}://{host_header}/api/onedrive/callback"
            return self._send(200, {
                "is_local": is_local,
                "host": host_header,
                "using_public": using_public,
                "public_callback": public_callback,
                "needs_azure_app": (not is_local) and using_public,
                "manual_code_mode": (not is_local) and using_public,
                "recommended_redirect": public_callback,
            })

        if path == "/api/onedrive/folders":
            folder = query.get("path", [""])[0]
            try:
                return self._send(200, onedrive.list_folders(folder))
            except Exception as exc:
                return self._send(500, {"error": str(exc)[:200]})

        if path.startswith("/api/onedrive/file/"):
            gid = path.split("/")[-1]
            if not gid.isdigit():
                return self._send(400, {"error": "非法 gid"})
            meta = store.load_meta(DATA_ROOT, gid) or {}
            remote = (meta.get("onedrive") or {}).get("remote_path", "")
            if not remote:
                return self._send(404, {"error": "该画廊尚未转存"})
            try:
                info = onedrive.file_info(remote)
            except Exception as exc:
                return self._send(500, {"error": str(exc)[:200]})
            if not info:
                return self._send(404, {"error": "OneDrive 上文件不存在（可能被手动删除）"})
            return self._send(200, {
                "webUrl": info.get("webUrl", ""),
                "name": info.get("name", ""),
                "size": info.get("size", 0),
            })

        if path in ("/", "/index.html"):
            index = FRONTEND_DIR / "index.html"
            if not index.exists():
                return self._send(404, "前端页面不存在")
            return self._send(200, index.read_text(encoding="utf-8"), "text/html; charset=utf-8")

        if path == "/static/login.html":
            login = FRONTEND_DIR / "login.html"
            if not login.exists():
                return self._send(404, "登录页不存在")
            return self._send(200, login.read_text(encoding="utf-8"), "text/html; charset=utf-8")

        if path.startswith("/static/"):
            name = path[len("/static/"):]
            target = (FRONTEND_DIR / name).resolve()
            try:
                target.relative_to(FRONTEND_DIR.resolve())
            except ValueError:
                return self._send(404, "not found")
            if not target.exists():
                return self._send(404, "not found")
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            return self._send(200, target.read_bytes(), ctype)

        return self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        body = self._json_body()

        if path in ("/api/auth/setup", "/api/auth/login", "/api/auth/logout"):
            pass
        elif not auth.is_configured():
            self._send(503, {"error": "请先初始化登录密码", "needs_setup": True})
            return
        elif not self._require_auth():
            return

        if path == "/api/onedrive/token/import":
            """导入 token JSON：直接粘贴或上传文件都走这里"""
            try:
                raw = body.get("token")
                if isinstance(raw, str):
                    data = json.loads(raw)
                elif isinstance(raw, dict):
                    data = raw
                else:
                    return self._send(400, {"error": "token 格式无效"})
                required = ("access_token", "refresh_token", "client_id", "provider")
                missing = [k for k in required if not data.get(k)]
                if missing:
                    return self._send(400, {"error": f"token 缺少字段: {', '.join(missing)}"})
                if data.get("provider") not in ("global", "cn"):
                    data["provider"] = "global"
                onedrive.TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
                tmp = onedrive.TOKEN_FILE.with_suffix(".import.tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, onedrive.TOKEN_FILE)
                try:
                    os.chmod(onedrive.TOKEN_FILE, 0o600)
                except OSError:
                    pass
                st = onedrive.status()
                return self._send(200, {"ok": True, "status": st,
                                        "message": "token 导入成功" if st.get("connected") else "token 已导入，但状态检查未通过"})
            except (ValueError, TypeError) as exc:
                return self._send(400, {"error": f"JSON 解析失败: {exc}"})
            except Exception as exc:
                return self._send(500, {"error": str(exc)[:200]})

        if path == "/api/auth/setup":
            if auth.is_configured():
                return self._send(400, {"error": "账号已初始化"})
            if not auth.check_setup_token(body.get("setup_token", "")):
                return self._send(403, {"error": "初始化令牌无效"})
            username = body.get("username", "").strip()
            password = body.get("password", "")
            try:
                auth.set_password(username, password)
            except ValueError as exc:
                return self._send(400, {"error": str(exc)})
            token, expires = auth.create_session()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", auth.cookie_header(token))
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "expires_days": 30}).encode())
            return

        if path == "/api/auth/login":
            if not auth.verify_password(body.get("username", "").strip(), body.get("password", "")):
                return self._send(401, {"error": "用户名或密码错误"})
            token, expires = auth.create_session()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", auth.cookie_header(token))
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "expires_days": 30}).encode())
            return

        if path == "/api/auth/logout":
            auth.destroy_session(self._session_token())
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", auth.clear_cookie_header())
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return

        if path == "/api/onedrive/manual-code":
            """域名访问 + 公共凭据：粘贴浏览器地址栏里的回调 URL/授权码换取令牌"""
            pasted = str(body.get("code", "")).strip()
            # 兼容所有粘贴格式：
            #   ① 整段 URL: http://localhost:53682/?code=xxx&state=yyy
            #   ② 查询串:   code=xxx&state=yyy
            #   ③ 无前缀:   xxx&state=yyy （用户从地址栏只复制了参数部分）
            #   ④ 纯 code:  xxx
            if "://" in pasted:
                parsed_paste = urllib.parse.urlparse(pasted)
                query_str = parsed_paste.query
            else:
                query_str = pasted
            parsed_q = urllib.parse.parse_qs(query_str)
            if parsed_q.get("code"):
                # 标准格式：code=xxx&state=yyy（含完整 URL 或查询串）
                pasted = parsed_q["code"][0]
            elif "&state=" in pasted:
                # 用户只复制了参数部分：xxx&state=yyy（code 本身可能含 =，不能简单按 = 切）
                parts = pasted.split("&state=", 1)
                pasted = parts[0].lstrip("?")
                parsed_q["state"] = [parts[1]]
            # 否则视为纯 code（微软 code 可能含 = 或 ~，原样保留）
            # 粘贴内容里的 state 是微软回调真实返回的，优先于前端记录的
            if parsed_q.get("state"):
                body["state"] = parsed_q["state"][0]
            state = str(body.get("state", "")).strip()
            if not pasted:
                return self._send(400, {"error": "授权码为空，请复制地址栏中 code= 后面的内容"})
            if state not in OD_STATES:
                return self._send(400, {"error": "state 校验失败，请重新点「连接 OneDrive」发起授权"})
            octx = OD_STATES.pop(state)
            if time.time() - octx["time"] > 600:
                return self._send(400, {"error": "授权请求已过期（10 分钟），请重新发起"})
            try:
                tokens = onedrive.exchange_code(
                    pasted, octx["client_id"], octx["client_secret"],
                    octx["redirect_uri"], octx["provider"],
                )
                if "access_token" not in tokens:
                    raise RuntimeError(tokens.get("error_description", tokens.get("error", "未知错误")))
                onedrive.save_tokens(tokens, octx["client_id"], octx["client_secret"], octx["provider"])
            except Exception as exc:
                return self._send(500, {"error": f"换取令牌失败：{exc}"})
            return self._send(200, {"ok": True, "status": onedrive.status()})

        if path == "/api/config/cookie":
            site = body.get("site", "")
            cookies = body.get("cookies", {})
            if site not in eh_client.SITE_PRESETS:
                return self._send(400, {"error": "未知站点"})
            cfg = load_cfg()
            cfg.setdefault("sites", {}).setdefault(site, {})["cookies"] = cookies
            save_cfg(cfg)
            return self._send(200, {"ok": True, "site": site})

        if path == "/api/batch/download":
            gids = [str(g).strip() for g in (body.get("gids") or []) if str(g).isdigit()]
            if not gids:
                return self._send(400, {"error": "没有选中画廊"})
            ok, snap = start_task("batch_download", lambda: run_download_batch(gids), _gids_label(gids, "批量下载"))
            if not ok:
                return self._send(409, {"error": "已有任务在运行", "task": snap})
            return self._send(200, {"ok": True, "count": len(gids), "task": snap})

        if path == "/api/batch/delete":
            gids = [str(g).strip() for g in (body.get("gids") or []) if str(g).isdigit()]
            delete_remote = bool(body.get("delete_remote", True))
            if not gids:
                return self._send(400, {"error": "没有选中画廊"})
            ok, snap = start_task("batch_delete", lambda: run_delete_batch(gids, delete_remote), _gids_label(gids, "批量取消收藏"))
            if not ok:
                return self._send(409, {"error": "已有任务在运行", "task": snap})
            return self._send(200, {"ok": True, "count": len(gids), "task": snap})

        if path == "/api/task/cancel":
            ok = request_cancel()
            return self._send(200, {"ok": ok, "task": task_snapshot(),
                                    "message": "已发送取消请求" if ok else "当前没有运行中的任务"})

        if path.startswith("/api/task/queue/cancel/"):
            task_id = path.split("/")[-1]
            ok = cancel_queued(int(task_id)) if task_id.isdigit() else False
            return self._send(200, {"ok": ok, "queue": queue_snapshot()})

        if path == "/api/task/queue/clear":
            n = clear_queue()
            return self._send(200, {"ok": True, "cleared": n, "queue": queue_snapshot()})

        if path == "/api/sync":
            ok, snap = start_task("sync", run_sync, "抓取收藏夹")
            if not ok:
                return self._send(409, {"error": "已有任务在运行", "task": snap})
            with SCHED_LOCK:
                SCHED["last_run"] = time.time()
            return self._send(200, {"ok": True, "task": snap})

        if path == "/api/favcat/move":
            """修改 EH 收藏夹分类：把 gid 移到指定分类，或从 EH 移除收藏"""
            gid = str(body.get("gid", "")).strip()
            target = body.get("target", "")  # 'fav0'..'fav9' 或 'delete'
            if not gid.isdigit() or target not in (["delete"] + [f"fav{i}" for i in range(10)]):
                return self._send(400, {"error": "参数无效"})
            meta = store.load_meta(DATA_ROOT, gid)
            if not meta:
                return self._send(404, {"error": "画廊不存在"})
            cfg = load_cfg()
            eh_client.install_proxy(cfg.get("proxy", ""))
            site_key = meta.get("source_site", "e")
            site_cfg = (cfg.get("sites") or {}).get(site_key) or {}
            site = dict(eh_client.SITE_PRESETS.get(site_key, eh_client.SITE_PRESETS["e"]))
            site["key"] = site_key
            cookies = site_cfg.get("cookies") or {}
            ok, msg = probe.favcat_action(site, eh_client.cookie_header(cookies), gid, target)
            if not ok:
                return self._send(500, {"error": f"EH 操作失败: {msg}"})
            # 更新本地记录的分类名
            if target == "delete":
                m = store.load_meta(DATA_ROOT, gid) or {}
                m["favcat"] = ""
                store.save_meta(DATA_ROOT, gid, m)
                detail = f"从 EH 移除收藏 {gid}"
            else:
                idx = int(target[3:])
                fc_path = DATA_ROOT / "_favcats.json"
                name = f"分类 {idx}"
                if fc_path.exists():
                    try:
                        allc = json.loads(fc_path.read_text(encoding="utf-8"))
                        for c in allc.get(site_key, []):
                            if c["index"] == idx:
                                name = c["name"]
                                break
                    except (OSError, ValueError):
                        pass
                m = store.load_meta(DATA_ROOT, gid) or {}
                m["favcat"] = name
                store.save_meta(DATA_ROOT, gid, m)
                detail = f"移动 {gid} 到收藏夹「{name}」"
            sync_history.add("favcat", count=1, gids=[gid], detail=detail)
            return self._send(200, {"ok": True, "detail": detail})

        if path == "/api/gallery/delete":
            """取消收藏：先从 EH 网站移除收藏，再删本地数据 + OneDrive 文件（可选）"""
            gid = str(body.get("gid", "")).strip()
            if not gid.isdigit():
                return self._send(400, {"error": "非法 gid"})
            meta = store.load_meta(DATA_ROOT, gid)
            if not meta:
                return self._send(404, {"error": "画廊不存在"})
            delete_remote = bool(body.get("delete_remote", True))
            remote_result = None
            cfg = load_cfg()
            # 1) 先真正取消 EH 网站收藏；失败则保留本地（否则同步后又回来）
            eh_ok, eh_detail = remove_eh_favorite(gid, meta, cfg)
            if not eh_ok:
                return self._send(500, {"error": f"EH 取消收藏失败，已保留本地数据：{eh_detail}"})
            # 2) 删远端（失败则保留本地，避免数据两失）
            od = meta.get("onedrive") or {}
            remote_path = od.get("remote_path", "")
            if delete_remote and od.get("state") == "done" and remote_path:
                try:
                    remote_result = onedrive.delete_remote(remote_path)
                except Exception as exc:
                    return self._send(500, {"error": f"EH 已取消收藏，但删除 OneDrive 文件失败，已保留本地数据: {exc}"})
            # 3) 再删本地（含在线观看缓存）
            store.delete_gallery(DATA_ROOT, gid)
            import shutil
            shutil.rmtree(DATA_ROOT / "_cache" / gid, ignore_errors=True)
            sync_history.add("delete", count=1, gids=[gid],
                             detail=f"取消收藏 {gid}（EH已移除）" + ("（含 OneDrive 文件）" if remote_result else ""))
            return self._send(200, {"ok": True, "gid": gid,
                                    "remote_deleted": bool(remote_result),
                                    "eh_removed": True})

        if path == "/api/config/basic":
            cfg = load_cfg()
            if "max_pages" in body:
                cfg["max_pages"] = max(0, int(body["max_pages"]))
            if "delay" in body:
                cfg["delay"] = max(0.5, min(10.0, float(body["delay"])))
            if "download_delay" in body:
                cfg["download_delay"] = max(0, min(5, float(body["download_delay"])))
            if "download_workers" in body:
                cfg["download_workers"] = max(1, min(16, int(body["download_workers"])))
            if "stall_timeout_sec" in body:
                cfg["stall_timeout_sec"] = max(60, min(3600, int(body["stall_timeout_sec"])))
            if "serial_mode" in body:
                cfg["serial_mode"] = bool(body["serial_mode"])
            if "fadvise_enabled" in body:
                cfg["fadvise_enabled"] = bool(body["fadvise_enabled"])
            if "max_pages_filter" in body:
                cfg["max_pages_filter"] = max(0, int(body["max_pages_filter"]))
            if "pages_fetch_concurrency" in body:
                cfg["pages_fetch_concurrency"] = max(1, min(8, int(body["pages_fetch_concurrency"])))
            if "pages_fetch_throttle" in body:
                cfg["pages_fetch_throttle"] = max(0, min(3.0, float(body["pages_fetch_throttle"])))
            if "io_guard_enabled" in body:
                cfg["io_guard_enabled"] = bool(body["io_guard_enabled"])
            if "io_guard_high" in body:
                cfg["io_guard_high"] = max(5, min(100, float(body["io_guard_high"])))
            if "io_guard_low" in body:
                cfg["io_guard_low"] = max(1, min(90, float(body["io_guard_low"])))
            save_cfg(cfg)
            return self._send(200, {"ok": True, "max_pages": cfg.get("max_pages", 0),
                                    "download_delay": cfg.get("download_delay", 0.15)})

        if path == "/api/config/storage":
            cfg = load_cfg()
            if "min_free_gb" in body:
                cfg["min_free_gb"] = max(0.5, float(body["min_free_gb"]))
            save_cfg(cfg)
            return self._send(200, {"ok": True, "min_free_gb": cfg["min_free_gb"]})

        if path == "/api/config/schedule":
            enabled = bool(body.get("enabled", False))
            interval = float(body.get("interval_hours", 24))
            interval = max(0.5, min(interval, 720))
            cfg = load_cfg()
            cfg["schedule"] = {"enabled": enabled, "interval_hours": interval}
            save_cfg(cfg)
            with SCHED_LOCK:
                SCHED["enabled"] = enabled
                SCHED["interval_hours"] = interval
                SCHED["next_run"] = time.time() + interval * 3600 if enabled else None
            return self._send(200, {
                "ok": True, "enabled": enabled, "interval_hours": interval,
                "next_run": SCHED["next_run"],
            })

        if path == "/api/config/onedrive":
            cfg = load_cfg()
            od = dict(cfg.get("onedrive") or {})
            for key in ("provider", "client_id", "client_secret", "folder", "redirect_uri"):
                if key in body:
                    od[key] = body[key]
            if "quality" in body:
                q = body["quality"]
                od["quality"] = q if q in ("original", "standard") else "original"
            elif "prefer_original" in body:  # 兼容旧配置
                od["quality"] = "original" if body["prefer_original"] else "standard"
            cfg["onedrive"] = od
            save_cfg(cfg)
            return self._send(200, {"ok": True})

        if path == "/api/onedrive/verify":
            ok, snap = start_task("verify", run_verify, "核对 OneDrive")
            if not ok:
                return self._send(409, {"error": "已有任务在运行", "task": snap})
            return self._send(200, {"ok": True, "task": snap})

        if path == "/api/onedrive/upload-all":
            status_result = onedrive.status()
            if not status_result.get("connected"):
                return self._send(400, {"error": "请先授权 OneDrive"})
            only_failed = bool(body.get("only_failed", False))
            specified = [str(g).strip() for g in (body.get("gids") or []) if str(g).isdigit()]
            if specified:
                # 批量选择：只转存指定的，仍跳过已 done
                gids = []
                for gid in specified:
                    meta = store.load_meta(DATA_ROOT, gid)
                    st = (meta.get("onedrive") or {}).get("state") if meta else None
                    if not meta or st in ("done", "uploading", "gone"):
                        continue
                    gids.append(gid)
            else:
                gids = []
                # 一键转存过滤超大漫画（页数阈值可设，默认500；0=不过滤）
                cfg = load_cfg()
                max_pages_filter = float(cfg.get("max_pages_filter", 500))
                skipped_big = 0
                for item in store.list_all(DATA_ROOT):
                    od = item.get("onedrive") or {}
                    if od.get("state") in ("done", "uploading", "gone"):
                        continue
                    if only_failed and od.get("state") != "failed":
                        continue
                    if max_pages_filter > 0:
                        try:
                            if int(item.get("filecount") or 0) > max_pages_filter:
                                skipped_big += 1
                                continue
                        except (ValueError, TypeError):
                            pass
                    gids.append(item["gid"])
                if skipped_big:
                    print(f"[转存] 按页数过滤跳过 {skipped_big} 个 >{int(max_pages_filter)} 页的画廊")
            if not gids:
                return self._send(200, {"ok": True, "message": "没有需要转存的画廊", "count": 0})
            method = body.get("method", "pages")
            dltype = body.get("dltype", "res")
            if method not in ("pages", "archive"):
                method = "pages"
            if dltype not in ("org", "res"):
                dltype = "res"
            ok, snap = start_upload(gids, method, dltype)
            if not ok:
                return self._send(409, {"error": "已有任务在运行", "task": snap})
            return self._send(200, {"ok": True, "count": len(gids), "task": snap})

        if path.startswith("/api/onedrive/upload/"):
            gid = path.split("/")[-1]
            if not gid.isdigit():
                return self._send(400, {"error": f"非法 gid: {gid[:40]}"})
            meta = store.load_meta(DATA_ROOT, gid)
            if not meta:
                return self._send(404, {"error": "画廊不存在"})
            if (meta.get("onedrive") or {}).get("state") == "uploading":
                return self._send(409, {"error": "该画廊正在转存中，请勿重复提交"})
            status_result = onedrive.status()
            if not status_result.get("connected"):
                return self._send(400, {"error": "请先授权 OneDrive"})
            method = body.get("method", "pages")
            dltype = body.get("dltype", "res")
            if method not in ("pages", "archive"):
                method = "pages"
            ok, snap = start_upload([gid], method, dltype)
            if not ok:
                return self._send(409, {"error": "已有任务在运行", "task": snap})
            return self._send(200, {"ok": True, "task": snap})

        if path.startswith("/api/download/"):
            gid = path.split("/")[-1]
            if not gid.isdigit():
                return self._send(400, {"error": "非法 gid"})
            meta = store.load_meta(DATA_ROOT, gid) or {}
            od = meta.get("onedrive") or {}
            if od.get("state") != "done" or not od.get("remote_path"):
                return self._send(400, {"error": "该画廊尚未转存到 OneDrive"})
            ok, snap = start_task("download_local", lambda: run_download_local(gid), _gids_label([gid], "下载"))
            if not ok:
                return self._send(409, {"error": "已有任务在运行", "task": snap})
            return self._send(200, {"ok": True, "task": snap})

        return self._send(404, {"error": "not found"})


class DualStackHTTPServer(ThreadingHTTPServer):
    """同时监听 IPv4 和 IPv6，避免 localhost 解析到 ::1 时连不上"""

    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def main():
    host = sys.argv[1] if len(sys.argv) > 1 else "::"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8765
    init_runtime()
    init_scheduler()
    if host in ("::", "*"):
        # 本机默认：双栈，localhost(::1) 和 127.0.0.1 都能连
        server = DualStackHTTPServer(("::", port), Handler)
        shown = "localhost / 127.0.0.1"
    elif host == "0.0.0.0":
        # 服务器/Docker：明确 IPv4 通配（容器内 IPv6 常不可用）
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
        shown = "0.0.0.0"
    else:
        server = ThreadingHTTPServer((host, port), Handler)
        shown = host
    print(f"[启动] 服务地址 http://{shown}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[退出] 收到中断")
        server.shutdown()


if __name__ == "__main__":
    main()
