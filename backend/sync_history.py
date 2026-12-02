"""同步历史记录：记录每次抓取收藏夹/转存/下载/核对的详细信息

存 data/.sync_history.json，保留最近 50 条。
"""

import time
from pathlib import Path

import store

HISTORY_FILE = Path(__file__).resolve().parent.parent / "data" / ".sync_history.json"
MAX_RECORDS = 50


def _read():
    if not HISTORY_FILE.exists():
        return []
    try:
        import json
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def add(action, count=0, gids=None, detail="", extra=None):
    """记一条历史。action: sync | upload | download | verify"""
    records = _read()
    rec = {
        "id": f"{int(time.time()*1000)}",
        "action": action,
        "at": time.time(),
        "count": count,
        "gids": (gids or [])[:200],  # 最多存 200 个 gid，避免文件过大
        "detail": detail,
    }
    if extra:
        rec.update(extra)
    records.insert(0, rec)
    records = records[:MAX_RECORDS]
    store.atomic_write_json(HISTORY_FILE, records)
    return rec


def list_all():
    return _read()


def latest(action=None):
    records = _read()
    if action:
        for r in records:
            if r.get("action") == action:
                return r
    return records[0] if records else None


def format_time(ts):
    import datetime
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "-"
