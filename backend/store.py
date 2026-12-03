"""纯文件存储层

目录约定：
    data/
      {gid}/
        cover.webp      封面（本地缓存，前端直接引用，不依赖 EH Cookie）
        meta.json       元数据（标题/标签/分类/页数/站点/来源）
        state.txt       任务状态（pending | downloading | done | failed）
        error.txt       失败原因（仅 failed 时存在）
      _index.json       可选：加速用的内存索引快照（前端首次加载读它）

设计原则：
- 每个 gallery 一个目录，自包含，可直接拷贝/备份/删除
- gid 天然去重（表站/里站同一画廊只存一份）
- meta.json 原子写（temp + rename），避免写一半崩溃导致文件损坏
- 不依赖任何数据库，单用户场景足够
"""

import json
import os
import tempfile
import time
from pathlib import Path

VALID_STATES = ("pending", "downloading", "done", "failed")


def gallery_dir(data_root, gid):
    return Path(data_root) / str(gid)


def meta_path(data_root, gid):
    return gallery_dir(data_root, gid) / "meta.json"


def state_path(data_root, gid):
    return gallery_dir(data_root, gid) / "state.txt"


def atomic_write_text(path, text):
    """原子写：先写同目录临时文件再 rename，防止写一半留下损坏文件"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj):
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2))


def ensure_gallery(data_root, gid):
    d = gallery_dir(data_root, gid)
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_meta(data_root, gid, meta):
    """保存元数据；已存在的字段做合并，不覆盖本地已下载状态等字段"""
    path = meta_path(data_root, gid)
    existing = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
    merged = dict(existing)
    merged.update(meta)
    merged["gid"] = str(gid)
    atomic_write_json(path, merged)
    return merged


def load_meta(data_root, gid):
    path = meta_path(data_root, gid)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def set_state(data_root, gid, state, error=None):
    if state not in VALID_STATES:
        raise ValueError(f"非法状态: {state}")
    ensure_gallery(data_root, gid)
    atomic_write_text(state_path(data_root, gid), state)
    err_path = gallery_dir(data_root, gid) / "error.txt"
    if error:
        atomic_write_text(err_path, str(error))
    elif err_path.exists():
        err_path.unlink()


def get_state(data_root, gid):
    path = state_path(data_root, gid)
    if not path.exists():
        return "pending"
    try:
        value = path.read_text(encoding="utf-8").strip()
        return value if value in VALID_STATES else "pending"
    except OSError:
        return "pending"


def cover_path(data_root, gid):
    return gallery_dir(data_root, gid) / "cover.webp"


def has_cover(data_root, gid):
    return cover_path(data_root, gid).exists()


def list_all(data_root):
    """扫描所有画廊目录，返回元数据列表（供前端建内存索引）"""
    root = Path(data_root)
    if not root.exists():
        return []
    result = []
    for d in root.iterdir():
        if not d.is_dir() or d.name.startswith("_"):
            continue
        if not d.name.isdigit():
            continue
        meta = load_meta(data_root, d.name)
        if not meta:
            continue
        item = dict(meta)
        item["gid"] = d.name
        item["state"] = get_state(data_root, d.name)
        item["has_cover"] = has_cover(data_root, d.name)
        err = d / "error.txt"
        if err.exists():
            try:
                item["error"] = err.read_text(encoding="utf-8").strip()
            except OSError:
                pass
        result.append(item)
    result.sort(key=lambda x: int(x["gid"]), reverse=True)
    return result


def delete_gallery(data_root, gid):
    """彻底删除一个画廊的本地数据（目录、元数据、封面、zip、state）"""
    import shutil
    d = gallery_dir(data_root, str(gid))
    if d.is_dir():
        shutil.rmtree(d)
        return True
    return False


def archive_path(data_root, gid):
    """本地暂存 zip 的路径（上传 OneDrive 成功后删除）"""
    return gallery_dir(data_root, gid) / "archive.zip"


def has_archive(data_root, gid):
    """是否还有本地 zip 未转存"""
    return archive_path(data_root, gid).exists()


def set_od_state(data_root, gid, state, remote_path=None, error=None):
    """记录 OneDrive 同步状态，写入 meta.json 的 onedrive 字段

    state: pending | uploading | done | failed | missing | gone（原画廊已从 EH 删除）
    """
    meta = load_meta(data_root, gid) or {}
    od = {
        "state": state,
        "remote_path": remote_path or meta.get("onedrive", {}).get("remote_path", ""),
        "uploaded_at": time.time() if state == "done" else meta.get("onedrive", {}).get("uploaded_at"),
        "error": error,
    }
    meta["onedrive"] = od
    atomic_write_json(meta_path(data_root, gid), meta)
    return od


def stats(data_root):
    items = list_all(data_root)
    by_state, by_cat, by_od = {}, {}, {}
    for it in items:
        by_state[it["state"]] = by_state.get(it["state"], 0) + 1
        cat = it.get("favcat") or "(未分类)"
        by_cat[cat] = by_cat.get(cat, 0) + 1
        od_state = (it.get("onedrive") or {}).get("state", "pending")
        by_od[od_state] = by_od.get(od_state, 0) + 1
    return {
        "total": len(items),
        "by_state": by_state,
        "by_category": by_cat,
        "by_onedrive": by_od,
        "with_cover": sum(1 for it in items if it.get("has_cover")),
        "with_local_archive": sum(1 for it in items if has_archive(data_root, it["gid"])),
    }


def disk_usage(path="."):
    """返回磁盘剩余空间（GB）与使用率"""
    try:
        st = os.statvfs(path) if hasattr(os, "statvfs") else None
        if st:
            free = st.f_bavail * st.f_frsize
            total = st.f_blocks * st.f_frsize
            return {"free_gb": round(free / 1024**3, 2),
                    "total_gb": round(total / 1024**3, 2),
                    "used_pct": round((total - free) / total * 100, 1) if total else 0}
    except Exception:
        pass
    # Windows: 用 ctypes
    try:
        import ctypes
        free_bytes = ctypes.c_ulonglong(0)
        total_bytes = ctypes.c_ulonglong(0)
        ctypes.windll.kernel32.GetDiskFreeSpaceExW(
            ctypes.c_wchar_p(str(path)), None,
            ctypes.byref(total_bytes), ctypes.byref(free_bytes),
        )
        total = total_bytes.value
        free = free_bytes.value
        return {"free_gb": round(free / 1024**3, 2),
                "total_gb": round(total / 1024**3, 2),
                "used_pct": round((total - free) / total * 100, 1) if total else 0}
    except Exception:
        return {"free_gb": None, "total_gb": None, "used_pct": None}


def human_size(num_bytes):
    """字节数转可读单位"""
    if not num_bytes:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num_bytes < 1024 or unit == "TB":
            return f"{num_bytes:.1f} {unit}" if unit != "B" else f"{int(num_bytes)} B"
        num_bytes /= 1024


def local_archives_bytes(data_root):
    total = 0
    for d in Path(data_root).iterdir():
        if d.is_dir() and d.name.isdigit():
            z = d / "archive.zip"
            if z.exists():
                total += z.stat().st_size
    return total


def local_archives_size(data_root):
    """本地 zip 总大小（可读字符串）"""
    return human_size(local_archives_bytes(data_root))
